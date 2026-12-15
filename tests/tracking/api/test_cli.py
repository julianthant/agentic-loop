from contextlib import redirect_stderr
import io
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from unittest import TestCase
from unittest.mock import patch

from fleet.cli import main
from tests.config import write_workflows


class ServeCommandTest(TestCase):
    def test_serve_loads_checkout_roots_and_runs_the_tracking_service(self):
        for config_line, expected in (("", True), ("allow_ci_rerun = false", False),
                                      ('allow_ci_rerun = "false"', None)):
            with self.subTest(config_line=config_line):
                self.check_project_rerun_config(config_line, expected)

    def check_project_rerun_config(self, config_line, expected):
        config = f"""
repository = "team/project"
board = 1
base_branch = "main"
task_ci_workflow = "ci.yml"
release_workflow = "release.yml"
staging_branch = "preview"
production_branch = "main"
{config_line}

[hosts.local]
checkout = "checkout"
"""
        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            write_workflows(root, "release.yml")
            (root / "fleet.toml").write_text(config)
            (root / ".gitignore").write_text("roadmap/\n")
            (root / "config").mkdir()
            (root / "config" / "config.toml").write_text("[tracking]\nrest_hourly_limit = 3200\n")
            error = io.StringIO()
            code_root = Path(__file__).resolve().parents[3]
            prepared = {}

            def prepare(checkout):
                prepared["root"] = checkout
                return checkout / "page"

            with (
                redirect_stderr(error),
                patch.dict("os.environ", {"GH_TOKEN": "fixture", "FLEET_CONFIG_DIR": str(root / "config")}),
                patch("fleet.cli.serve.Poller") as poller,
                patch("fleet.cli.serve.make_server") as server,
                patch("fleet.cli.serve.Orca") as orca,
                patch("fleet.cli.serve.checkout_head", return_value="a" * 40) as head,
                patch("fleet.cli.serve.exit_when_stale") as on_stale,
                patch("fleet.cli.serve.prepare_page", side_effect=prepare),
                patch.object(Thread, "join", autospec=True, side_effect=Thread.join) as join,
            ):
                orca.return_value.open_terminal.return_value = "fixture-terminal"
                code = main(["serve", str(root), "--port", "0"])
                if expected is None:
                    self.assertEqual(code, 1)
                    self.assertIn("'allow_ci_rerun' must be a bool", error.getvalue())
                    server.assert_not_called()
                    self.assertEqual(prepared, {})
                    return
                self.assertEqual(code, 0, error.getvalue())
                self.assertEqual(len({call.args[0] for call in join.call_args_list}), 3)
            service = server.call_args.args[1]
            self.assertNotEqual(root, code_root)
            self.assertEqual(prepared["root"], code_root)
            self.assertEqual(server.call_args.kwargs["page"], code_root / "page")
            head.assert_called_once_with(code_root)
            self.assertEqual(service.code_root, code_root)
            self.assertEqual(service.code_started, "a" * 40)
            self.assertEqual(on_stale.call_args.args[:2], (code_root, "a" * 40))
            project = service.read("projects", None, None)[0]
            self.assertEqual(project["repository"], "team/project")
            self.assertIs(project["allow_ci_rerun"], expected)
            self.assertEqual(list(project["hosts"]), ["local"])
            self.assertEqual(service.projects["team/project"].database, root / "roadmap" / "project.sqlite3")
            server.return_value.__enter__.return_value.serve_forever.assert_called_once()
            poller.return_value.run.assert_called_once()
            self.assertEqual(poller.call_args.kwargs["hourly_limits"], {"rest": 3200})

    def test_serve_requires_github_authentication(self):
        error = io.StringIO()
        with patch.dict("os.environ", clear=True), redirect_stderr(error):
            self.assertEqual(main(["serve", "."]), 1)
        self.assertIn("requires authentication", error.getvalue())

    def test_tracking_limit_defaults_and_rejects_invalid_machine_values(self):
        from fleet.config import ConfigError, load_machine
        from fleet.tracking.poller import Poller

        with TemporaryDirectory() as folder:
            env = {"FLEET_CONFIG_DIR": folder}
            limits = load_machine(env)["hourly_limits"]
            self.assertEqual(Poller([], None, hourly_limits=limits).status()["rest"]["hourly_limit"], 4000)
            for value in ("true", "0", "-1", "1.5"):
                with self.subTest(value=value), self.assertRaisesRegex(ConfigError, "rest_hourly_limit"):
                    (Path(folder) / "config.toml").write_text(f"[tracking]\nrest_hourly_limit = {value}\n")
                    load_machine(env)
