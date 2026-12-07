import os
from unittest.mock import patch

from fleet.config.machine import load_machine
from tests.cli.test_review import CODER, SHA, CommandCase


class LegacyReviewTest(CommandCase):
    def test_legacy_review_excludes_the_coder_model(self):
        self.tracking.coder_sessions = []

        code, output = self.invoke("review", SHA)

        self.assertEqual(code, 0, output)
        self.assertEqual([start["model"] for start in self.orca.starts], ["claude-sonnet-5-5"])

    def test_legacy_review_excludes_every_model_in_the_route_history(self):
        opus = "claude/claude-opus-5-5/medium"
        self.tracking.lease("coder")["coder_routes"] = [CODER["route"], opus]
        self.tracking.coder_sessions = []
        self.tracking.accounts.append(self.tracking.accounts[0] | {
            "key": {"host": "mac", "agent": "antigravity", "account": "ag1"},
        })
        with patch.dict(os.environ, {"FLEET_CONFIG_DIR": self.config}):
            machine = load_machine()
        machine["tiers"]["normal"] = [CODER["route"], opus, "antigravity/gemini-4-neon-high/-"]

        with patch("fleet.cli.review.load_machine", return_value=machine):
            code, output = self.invoke("review", SHA)

        self.assertEqual(code, 0, output)
        self.assertEqual([start["model"] for start in self.orca.starts], ["gemini-4-neon-high"])

    def test_review_uses_the_coder_history_when_the_head_is_the_oldest_recorded_base(self):
        self.tracking.coder_sessions[0]["base"] = SHA
        self.tracking.ancestry = {SHA: {SHA: True}}
        self.tracking.lease("coder")["coder_routes"] = [CODER["route"]]

        code, output = self.invoke("review", SHA)

        self.assertEqual(code, 0, output)
        self.assertEqual([start["model"] for start in self.orca.starts], ["claude-sonnet-5-5"])
        self.assertEqual(self.tracking.writes[-1]["legacy_base"], SHA)
