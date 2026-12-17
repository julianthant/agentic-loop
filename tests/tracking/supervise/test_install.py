import contextlib
import io
import os
import plistlib
import shlex
import tempfile
import unittest
from argparse import Namespace
from pathlib import Path
from unittest import mock

from fleet.cli import install
from fleet.github.checkout import git
from tests.config import write_workflows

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
        write_workflows(self.root, "release.yml")
        (self.root / "fleet.toml").write_text(PROJECT)
        self.environ = {"PATH": "/opt/tools/bin:/usr/bin", "FLEET_CONFIG_DIR": str(self.dir / "config")}

    def install(self, **flags):
        args = Namespace(**({"roots": [self.root], "bind": None, "port": None, "host_name": [], "roadmap_only": False} | flags))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = install.run_install(args, environ=self.environ, home=self.home, uid=501)
        return code, out.getvalue()

    def test_roadmap_only_survives_service_restarts(self):
        code, out = self.install(roadmap_only=True)
        self.assertEqual(code, 0, out)
        path = self.home / "Library" / "LaunchAgents" / "agentic-loop.fleet-serve.plist"
        self.assertIn("--roadmap-only", plistlib.loads(path.read_bytes())["ProgramArguments"])

    def test_template_holds_no_machine_specific_path(self):
        text = install.TEMPLATE.read_text()
        plist = plistlib.loads(install.TEMPLATE.read_bytes())
        self.assertNotIn(str(Path.home()), text)
        self.assertEqual(plist["ProgramArguments"][3:], ["@FLEET@", "@SERVE_ARGUMENTS@"])
        self.assertEqual({plist["EnvironmentVariables"]["PATH"], plist["StandardErrorPath"]}, {"@PATH@", "@LOG@"})

    def test_operator_secret_stays_out_of_the_service_environment(self):
        env = self.environ | {"FLEET_OPERATOR_TOKEN_SHA256": "a" * 64, "FLEET_OPERATOR_TOKEN": "private"}
        plist = install.render([], environ=env, log=self.dir / "log")
        self.assertEqual(plist["EnvironmentVariables"]["FLEET_OPERATOR_TOKEN_SHA256"], "a" * 64)
        self.assertNotIn("FLEET_OPERATOR_TOKEN", plist["EnvironmentVariables"])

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

    def launch(self, gh, **env):
        script = plistlib.loads(install.TEMPLATE.read_bytes())["ProgramArguments"][2]
        tools = Path(tempfile.mkdtemp(dir=self.dir))
        fakes = {"sleep": "exit 0", "gh": 'echo x >> "$CALLS"; calls=$(($(wc -l < "$CALLS"))); ' + gh,
                 "fleet": 'echo "${GH_TOKEN-unset}|${FLEET_TOKEN_ERROR-}|$(($(wc -l < "$CALLS")))"'}
        for name, body in fakes.items():
            (tools / name).write_text(f"#!/bin/sh\n{body}\n")
            (tools / name).chmod(0o755)
        command = shlex.join(["/bin/sh", "-c", script, str(tools / "fleet")])
        env |= {"PATH": f"{tools}:{os.environ['PATH']}", "CALLS": str(tools / "calls")}
        with mock.patch.dict("os.environ", env | {"GITHUB_TOKEN": ""}):
            os.environ.pop("GH_TOKEN", None)
            code, output = git(self.dir, "-c", "alias.launch=!" + command, "launch")
        self.assertEqual(code, 0, output)
        return output.strip().splitlines()[-1].split("|")

    def test_token_read_succeeds_on_the_final_attempt_with_one_call_each(self):
        gh = '[ $calls -eq 5 ] && echo fixture && exit 0; echo "keyring timed out" >&2; exit 1'
        self.assertEqual(self.launch(gh), ["fixture", "", "5"])

    def test_failed_token_reads_keep_their_cause(self):
        self.assertEqual(self.launch('echo "keyring timed out" >&2; exit 1'), ["unset", "keyring timed out", "5"])

    def test_a_hung_token_read_is_killed_and_named(self):
        token, cause, calls = self.launch("/bin/sleep 60", FLEET_TOKEN_TIMEOUT="1")
        self.assertEqual((token, calls), ("unset", "5"))
        self.assertIn("timed out after 1 s", cause)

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
