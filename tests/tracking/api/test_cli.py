from contextlib import redirect_stderr
import io
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from unittest import TestCase
from unittest.mock import patch

from fleet.cli import main


class ServeCommandTest(TestCase):
    def test_serve_loads_checkout_roots_and_runs_the_tracking_service(self):
        config = """
repository = "team/project"
board = 1
base_branch = "main"
task_ci_workflow = "ci.yml"
release_workflow = "release.yml"
staging_branch = "preview"
production_branch = "main"

[hosts.local]
checkout = "checkout"
"""
        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root / "fleet.toml").write_text(config)
            (root / ".gitignore").write_text("roadmap/\n")
            with (
                patch.dict("os.environ", {"GH_TOKEN": "fixture", "FLEET_CONFIG_DIR": str(root / "config")}),
                patch("fleet.cli.serve.Poller") as poller,
                patch("fleet.cli.serve.make_server") as server,
                patch("fleet.cli.serve.Orca") as orca,
                patch.object(Thread, "join", autospec=True, side_effect=Thread.join) as join,
            ):
                orca.return_value.open_terminal.return_value = "fixture-terminal"
                self.assertEqual(main(["serve", str(root), "--port", "0"]), 0)
                self.assertEqual(len({call.args[0] for call in join.call_args_list}), 2)
            service = server.call_args.args[1]
            self.assertEqual(service.read("projects", None, None)[0]["repository"], "team/project")
            self.assertEqual(service.projects["team/project"].database, root / "roadmap" / "project.sqlite3")
            server.return_value.__enter__.return_value.serve_forever.assert_called_once()
            poller.return_value.run.assert_called_once()

    def test_serve_requires_github_authentication(self):
        error = io.StringIO()
        with patch.dict("os.environ", clear=True), redirect_stderr(error):
            self.assertEqual(main(["serve", "."]), 1)
        self.assertIn("requires authentication", error.getvalue())
