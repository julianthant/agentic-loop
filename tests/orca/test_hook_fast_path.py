import io
import json
import os
import tempfile
import tomllib
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fleet.orca.adapter import run_orca
from fleet.orca.install_lease_hooks import install_worker_hooks
from fleet.orca.worker_environment import lease_environment, write_environment
from fleet.store.accounts import AccountsStore
from fleet.store.hook_binding import unbound

FLEET = Path(__file__).resolve().parents[2] / "bin" / "fleet"
PAYLOAD = json.dumps({"hook_event_name": "PreToolUse", "tool_use_id": "call", "tool_input": {}})
SESSION = {"FLEET_REPO": "example/project", "FLEET_ISSUE": "4", "FLEET_ROLE": "coder", "FLEET_DISPATCH_ID": "ctx"}


def run(argv, env):
    code, out, err = run_orca(argv, 30, input=PAYLOAD,
                              env={"PATH": os.environ["PATH"], "HOME": os.environ["HOME"], **env})
    return SimpleNamespace(returncode=code, stdout=out, stderr=err)


class HookCommandTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.stub = self.root / "fleet release/bin/fleet"
        self.stub.parent.mkdir(parents=True)
        self.marker = self.root / "ran"
        self.stub.write_text(f"#!/bin/sh\ntouch '{self.marker}'\n", encoding="utf-8")
        self.stub.chmod(0o755)

    def install(self):
        with redirect_stdout(io.StringIO()):
            install_worker_hooks(self.stub, root=self.root, platform="linux")
        claude = json.loads((self.root / "etc/claude-code/managed-settings.d/90-fleet-lease.json").read_text())
        codex = tomllib.loads((self.root / "etc/codex/requirements.toml").read_text())
        return (claude["hooks"]["PreToolUse"][0]["hooks"][0]["command"],
                codex["hooks"]["PreToolUse"][0]["hooks"][0]["command"])

    def test_both_installed_commands_start_fleet_only_inside_an_orca_terminal(self):
        claude, codex = self.install()
        self.assertEqual(claude, codex)
        self.assertTrue(claude.endswith(" lease hook"))
        for env in ({}, {"ORCA_TERMINAL_HANDLE": ""}):
            self.assertEqual(run(["/bin/sh", "-c", claude], env).returncode, 0)
            self.assertFalse(self.marker.exists())
        self.assertEqual(run(["/bin/sh", "-c", claude], {"ORCA_TERMINAL_HANDLE": "term_one"}).returncode, 0)
        self.assertTrue(self.marker.exists())

    def test_a_drop_in_with_the_earlier_command_is_recognized_and_replaced(self):
        drop_in = self.root / "etc/claude-code/managed-settings.d/90-fleet-lease.json"
        drop_in.parent.mkdir(parents=True)
        group = {"hooks": [{"type": "command", "command": f"'{self.stub}' lease hook", "timeout": 12,
                            "statusMessage": "Record Fleet lease activity"}]}
        drop_in.write_text(json.dumps({"hooks": {"PreToolUse": [group]}}), encoding="utf-8")
        claude, _ = self.install()
        self.assertIn("ORCA_TERMINAL_HANDLE", claude)


class Bindings:
    def setUp(self):
        self.config = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.env = {"FLEET_CONFIG_DIR": str(self.config), "ORCA_TERMINAL_HANDLE": "term_one"}

    def bind(self, terminal="term_one", config=None):
        config = config or self.config
        config.mkdir(parents=True, exist_ok=True)
        values = lease_environment("example/project", 4, "coder", config / "project.sqlite3",
                                   remote_worktree="/checkouts/task", tracking_url="https://tracking.example")
        write_environment(AccountsStore(config / "accounts.sqlite3"), terminal, values | {"FLEET_DISPATCH_ID": "ctx"})


class BindingGateTest(Bindings, unittest.TestCase):
    def test_a_session_outside_orca_is_unbound(self):
        self.assertTrue(unbound({}))
        self.assertTrue(unbound({**SESSION, "ORCA_TERMINAL_HANDLE": ""}))

    def test_session_variables_bind_without_a_store(self):
        self.assertFalse(unbound(self.env | SESSION))

    def test_a_terminal_is_unbound_without_a_store_or_its_row(self):
        self.assertTrue(unbound(self.env))
        self.bind("term_other")
        self.assertTrue(unbound(self.env))

    def test_a_published_binding_takes_the_full_hook(self):
        self.bind()
        self.assertFalse(unbound(self.env))

    def test_an_unreadable_store_takes_the_full_hook(self):
        (self.config / "accounts.sqlite3").write_text("not a database", encoding="utf-8")
        self.assertFalse(unbound(self.env))

    def test_without_a_config_variable_the_store_is_in_the_home_config_directory(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        terminal = {"ORCA_TERMINAL_HANDLE": "term_one"}
        with patch.dict(os.environ, {"HOME": str(home)}):
            self.assertTrue(unbound(terminal))
            self.bind(config=home / ".config" / "agentic-loop")
            self.assertFalse(unbound(terminal))


class FastPathTest(Bindings, unittest.TestCase):
    def hook(self):
        return run([str(FLEET), "lease", "hook"], self.env | {"PYTHONPROFILEIMPORTTIME": "1"})

    def test_an_unbound_orca_terminal_exits_before_fleet_loads(self):
        result = self.hook()
        self.assertEqual((result.returncode, result.stdout), (0, ""))
        self.assertNotIn("fleet.cli", result.stderr)

    def test_a_bound_terminal_still_runs_the_full_hook(self):
        self.bind()
        self.assertIn("fleet.cli", self.hook().stderr)
