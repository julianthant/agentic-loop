import io
import json
import tempfile
import tomllib
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from fleet.orca.install_lease_hooks import install_worker_hooks


class ManagedHooksTest(unittest.TestCase):
    def test_install_updates_only_fleet_entries_and_uninstall_removes_them(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        codex = root / "etc/codex/requirements.toml"
        codex.parent.mkdir(parents=True)
        original = '[[hooks.Stop]]\n[[hooks.Stop.hooks]]\ntype = "command"\ncommand = "existing-hook"\n'
        codex.write_text(original, encoding="utf-8")
        directory = root / "etc/claude-code"
        directory.mkdir(parents=True)
        settings = directory / "managed-settings.json"
        settings.write_text('{"permissions":{"deny":["Bash(existing)"]}}', encoding="utf-8")
        drop_in = directory / "managed-settings.d/90-fleet-lease.json"
        command = root / "fleet release with spaces/bin/fleet"
        log = io.StringIO()
        with redirect_stdout(log):
            install_worker_hooks(command, root=root, platform="linux")
            install_worker_hooks(command, root=root, platform="linux")
        self.assertEqual(log.getvalue().count("Wrote"), 2)
        self.assertIn("up to date", log.getvalue())
        codex_hooks = tomllib.loads(codex.read_text(encoding="utf-8"))["hooks"]
        self.assertEqual(set(codex_hooks), {"UserPromptSubmit", "PreToolUse", "PostToolUse", "Stop", "Interrupt"})
        self.assertEqual(codex_hooks["Stop"][0]["hooks"][0]["command"], "existing-hook")
        claude_hooks = json.loads(drop_in.read_text(encoding="utf-8"))["hooks"]
        self.assertIn("PostToolUseFailure", claude_hooks)
        command_string = claude_hooks["PreToolUse"][0]["hooks"][0]["command"]
        self.assertEqual(command_string, f"[ -z \"$ORCA_TERMINAL_HANDLE\" ] || '{command}' lease hook")
        with redirect_stdout(io.StringIO()):
            install_worker_hooks(command, root=root, platform="linux", remove=True)
        self.assertEqual(codex.read_text(encoding="utf-8"), original)
        self.assertFalse(drop_in.exists())
        self.assertEqual(settings.read_text(encoding="utf-8"), '{"permissions":{"deny":["Bash(existing)"]}}')
