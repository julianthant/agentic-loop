import io
import os
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

from fleet.cli import main
from fleet.loop.run.actions import Project
from fleet.loop.run.binding import coordinator
from fleet.orca import Orca
from fleet.store.accounts import AccountsStore
from tests.orca.test_adapter import Runner, ok


class LoopStartupTest(unittest.TestCase):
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
