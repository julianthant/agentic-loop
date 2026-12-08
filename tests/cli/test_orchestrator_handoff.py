import json
import os
from unittest import TestCase
from unittest.mock import patch

from tests.cli import test_controls as controls


class OrchestratorHandoffTest(TestCase):
    setUp = controls.ControlsTest.setUp
    orca_at = controls.ControlsTest.orca_at
    read_usage = controls.ControlsTest.read_usage
    fleet = controls.ControlsTest.fleet

    def test_orchestrator_handoff_opens_a_tab_on_the_orchestrator_model_then_closes_the_old_one(self):
        closed = []
        self.orca.call = lambda *args: closed.append(args) or {}
        path = self.root.parent / "orchestrator.md"
        path.write_text("state\n", encoding="utf-8")
        code, _, err = self.fleet("handoff", "--orchestrator", "--file", str(path), "--from", "term_old")
        self.assertEqual((code, err), (0, ""))
        [(_, opened)] = [call for call in self.orca.calls if call[0] == "open_terminal"]
        self.assertEqual(opened["title"], "orchestrator")
        self.assertTrue(opened["command"].startswith("claude --model opus --effort medium "))
        self.assertIn(str(path.resolve()), opened["command"])
        self.assertEqual(closed, [("terminal", "close", "--terminal", "term_old", "--tab")])
        self.assertEqual(self.accounts.check_state("orchestrator")["result"]["terminal"], "term_plain_1")

    def test_register_orchestrator_adopts_the_existing_terminal_without_opening_one(self):
        self.orca.titles["term_operator"] = "Current turn"
        with patch.dict(os.environ, {"ORCA_TERMINAL_HANDLE": "term_operator"}):
            code, out, err = self.fleet("handoff", "--register-orchestrator")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(json.loads(out)["terminal"], "term_operator")
        self.assertEqual(self.accounts.check_state("orchestrator")["result"]["terminal"], "term_operator")
        self.assertNotIn("open_terminal", [name for name, _ in self.orca.calls])
