import io
import os
import stat
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

from fleet.cli import main
from fleet.config.project import ConfigError
from fleet.loop.run.actions import Project
from fleet.loop.run.binding import coordinator
from fleet.orca import Orca
from fleet.store.accounts import AccountsStore
from tests.orca.test_adapter import Runner, ok


class LoopStartupTest(unittest.TestCase):
    def test_startup_error_creates_a_private_config_directory(self):
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder) / "missing-config"
            with (
                patch.dict(os.environ, {"FLEET_CONFIG_DIR": str(directory)}, clear=True),
                patch("fleet.cli.loop.load_machine", side_effect=ConfigError("invalid config")),
                redirect_stderr(io.StringIO()),
            ):
                self.assertEqual(main(["loop", folder]), 1)
            self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o700)
            [log] = (directory / "loop-logs").glob("*.log")
            self.assertIn("fleet loop: invalid config", log.read_text())

    def test_loop_mirrors_terminal_messages_to_a_dated_log_and_prunes_old_logs(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            logs = root / "loop-logs"
            logs.mkdir()
            expired = logs / "2026-11-23.log"
            boundary = logs / "2026-11-24.log"
            unrelated = logs / "notes.log"
            for path in (expired, boundary, unrelated):
                path.touch()
            now = datetime(2026, 12, 8, 1, 2, 3, tzinfo=UTC)
            terminal = io.StringIO()
            with (
                patch.dict(os.environ, {"FLEET_CONFIG_DIR": folder, "ORCA_TERMINAL_HANDLE": "pane-first"}),
                patch("fleet.cli.loop.projects_at", return_value=[]),
                patch("fleet.cli.loop.Orca"),
                patch("fleet.cli.loop.bind", return_value="run_fleet"),
                patch("fleet.cli.loop.Loop") as loop,
                patch("fleet.loop.run.log.datetime") as clock,
                redirect_stdout(terminal),
            ):
                clock.now.return_value = now

                def check(_):
                    log = loop.call_args.kwargs["log"]
                    log("fleet loop: first")
                    log("fleet loop: second")

                loop.return_value.run.side_effect = check
                self.assertEqual(main(["loop", folder]), 0)
            self.assertEqual(terminal.getvalue(), "fleet loop: first\nfleet loop: second\n")
            self.assertEqual((logs / "2026-12-08.log").read_text().splitlines(), [
                "2026-12-08T01:02:03Z fleet loop: first",
                "2026-12-08T01:02:03Z fleet loop: second",
            ])
            self.assertFalse(expired.exists())
            self.assertTrue(boundary.exists())
            self.assertTrue(unrelated.exists())

    def test_unknown_project_host_fails_validation_before_loop_start(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            example = Path(__file__).resolve().parents[2] / "docs" / "config" / "fleet.toml"
            (root / "fleet.toml").write_text(example.read_text())
            (root / "config.toml").write_text('[accounts]\nlocal_host = "laptop"\n')
            error = io.StringIO()
            with patch.dict(os.environ, {"FLEET_CONFIG_DIR": folder}, clear=True), redirect_stderr(error):
                self.assertEqual(main(["loop", folder]), 1)
            self.assertIn("unknown host 'desktop'", error.getvalue())

    def test_loop_creates_its_run_once_and_binds_before_each_start(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            project = Project("example-org/example-app", root, root / "project.sqlite3", "main", {"local": str(root)})
            run = {"run": {"id": "run_fleet"}}
            first = {"run": {"id": "run_fleet", "coordinator_handle": "pane-first"}}
            second = {"run": {"id": "run_fleet", "coordinator_handle": "pane-second"}}
            runner = Runner(ok(run), ok(first), ok({}), ok(second), ok({}))
            with (
                patch.dict(os.environ, {"FLEET_CONFIG_DIR": folder, "ORCA_TERMINAL_HANDLE": "pane-first"}),
                patch.object(Path, "home", return_value=root),
                patch("fleet.cli.loop.projects_at", return_value=[project]),
                patch("fleet.cli.loop.Orca", return_value=Orca(runner)),
                patch("fleet.cli.loop.Loop") as loop,
                patch("fleet.cli.loop.checkout_head", return_value="a" * 40) as head,
            ):
                def check(_):
                    last_run_command = [argv for argv in runner.calls if argv[1] == "orchestration"][-1]
                    self.assertEqual(last_run_command[2:5], ["run-use", "--id", "run_fleet"])
                    self.assertEqual(last_run_command[last_run_command.index("--from") + 1],
                                     os.environ["ORCA_TERMINAL_HANDLE"])
                    self.assertEqual(loop.call_args.kwargs["run"], "run_fleet")
                    if os.environ["ORCA_TERMINAL_HANDLE"] == "pane-first":
                        self.assertTrue(loop.call_args.kwargs["paused"])
                    else:
                        self.assertTrue(loop.call_args.args[4]["paused"])

                loop.return_value.run.side_effect = check
                self.assertEqual(main(["loop", folder, "--paused"]), 0)
                accounts = AccountsStore(root / "accounts.sqlite3")
                self.assertEqual(coordinator(accounts), "pane-first")
                code_root = Path(__file__).resolve().parents[2]
                self.assertNotEqual(root.resolve(), code_root)
                head.assert_called_once_with(code_root)
                recorded = accounts.check_state("loop_code")["result"]
                self.assertEqual((recorded["root"], recorded["commit"]), (str(code_root), "a" * 40))
                os.environ["ORCA_TERMINAL_HANDLE"] = "pane-second"
                (root / "config.toml").write_text("[loop]\npaused = true\n", encoding="utf-8")
                self.assertEqual(main(["loop", folder]), 0)
                self.assertEqual(coordinator(AccountsStore(root / "accounts.sqlite3")), "pane-second")
                recorded = accounts.check_state("loop_projects")["result"]
                self.assertEqual(recorded["projects"], [["example-org/example-app", str(root / "project.sqlite3")]])
            self.assertEqual([argv[2] for argv in runner.calls if argv[1] == "orchestration"],
                             ["run-create", "run-use", "run-use"])

    def test_no_terminal_means_no_loop_or_dispatch(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            project = Project("example-org/example-app", root, root / "project.sqlite3", "main", {"local": folder})
            error = io.StringIO()
            with (
                patch.dict(os.environ, {"FLEET_CONFIG_DIR": folder}, clear=True),
                patch("fleet.cli.loop.projects_at", return_value=[project]),
                patch("fleet.cli.loop.Loop") as loop,
                redirect_stderr(error),
            ):
                self.assertEqual(main(["loop", folder]), 1)
            self.assertIn("Orca terminal", error.getvalue())
            loop.assert_not_called()
