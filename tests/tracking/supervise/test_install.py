import contextlib
import io
import plistlib
import tempfile
import unittest
from argparse import Namespace
from pathlib import Path

from fleet.cli import install

PROJECT = """repository = "example-org/example-app"
board = 1
base_branch = "main"
task_ci_workflow = "ci.yml"
release_workflow = "release.yml"
staging_branch = "staging"
production_branch = "main"

[hosts.laptop]
checkout = "code/app"
"""


class InstallTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.dir = Path(directory.name)
        self.home = self.dir / "home"
        self.root = self.dir / "app"
        self.root.mkdir()
        (self.root / "fleet.toml").write_text(PROJECT)
        self.environ = {"PATH": "/opt/tools/bin:/usr/bin", "FLEET_CONFIG_DIR": str(self.dir / "config")}

    def install(self, **flags):
        args = Namespace(**({"roots": [self.root], "bind": None, "port": None, "host_name": []} | flags))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = install.run_install(args, environ=self.environ, home=self.home, uid=501)
        return code, out.getvalue()

    def test_template_holds_no_machine_specific_path(self):
        text = install.TEMPLATE.read_text()
        plist = plistlib.loads(install.TEMPLATE.read_bytes())
        self.assertNotIn(str(Path.home()), text)
        self.assertEqual(plist["ProgramArguments"][3:], ["@FLEET@", "@SERVE_ARGUMENTS@"])
        self.assertEqual({plist["EnvironmentVariables"]["PATH"], plist["StandardErrorPath"]}, {"@PATH@", "@LOG@"})

    def test_writes_the_entry_once_and_prints_the_load_command(self):
        code, out = self.install(port=8800)
        self.assertEqual(code, 0)
        path = self.home / "Library" / "LaunchAgents" / "agentic-loop.fleet-serve.plist"
        plist = plistlib.loads(path.read_bytes())
        self.assertEqual(plist["ProgramArguments"][3:],
                         [str(install.ROOT / "bin" / "fleet"), str(self.root.resolve()), "--port", "8800"])
        self.assertEqual(plist["EnvironmentVariables"], {"PATH": "/opt/tools/bin:/usr/bin"})
        self.assertEqual(plist["StandardErrorPath"], str(self.dir / "config" / "fleet-serve.log"))
        self.assertTrue(plist["KeepAlive"])
        self.assertIn(f"launchctl bootstrap gui/501 '{path}'", out)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)

        code, out = self.install(port=8800)
        self.assertEqual(code, 0)
        self.assertIn("up to date", out)

    def test_refuses_a_root_without_fleet_toml(self):
        (self.root / "fleet.toml").unlink()
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(self.install()[0], 1)
        self.assertFalse((self.home / "Library").exists())

    def test_uninstall_removes_the_entry_and_is_safe_to_repeat(self):
        self.install()
        for _ in range(2):
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(install.run_uninstall(Namespace(), home=self.home, uid=501), 0)
            self.assertIn("launchctl bootout gui/501/agentic-loop.fleet-serve", out.getvalue())
        self.assertFalse((self.home / "Library" / "LaunchAgents" / "agentic-loop.fleet-serve.plist").exists())


if __name__ == "__main__":
    unittest.main()
