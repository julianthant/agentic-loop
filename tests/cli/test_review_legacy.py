import os
from unittest.mock import patch

from fleet.config.machine import load_machine
from tests.cli.test_review import CODER, SHA, CommandCase


class LegacyReviewTest(CommandCase):
    def test_legacy_review_excludes_the_session_model_when_route_history_is_empty(self):
        self.tracking.coder_sessions = []
        self.tracking.lease("coder")["coder_routes"] = []

        code, output = self.invoke("review", SHA)

        self.assertEqual(code, 0, output)
        self.assertEqual([start["model"] for start in self.orca.starts], ["claude-sonnet-5-5"])

    def test_legacy_review_can_seat_an_earlier_coder_model(self):
        opus = "claude/claude-opus-5-5/medium"
        self.tracking.lease("coder")["coder_routes"] = [opus, CODER["route"]]
        self.tracking.coder_sessions = []
        with patch.dict(os.environ, {"FLEET_CONFIG_DIR": self.config}):
            machine = load_machine()
        machine["tiers"]["normal"] = [CODER["route"], opus]

        with patch("fleet.cli.review.load_machine", return_value=machine):
            code, output = self.invoke("review", SHA)

        self.assertEqual(code, 0, output)
        self.assertEqual([start["model"] for start in self.orca.starts], ["claude-opus-5-5"])

    def test_review_uses_the_coder_history_when_the_head_is_the_oldest_recorded_base(self):
        self.tracking.coder_sessions[0]["base"] = SHA
        self.tracking.ancestry = {SHA: {SHA: True}}
        self.tracking.lease("coder")["coder_routes"] = ["claude/claude-sonnet-5-5/medium", CODER["route"]]

        code, output = self.invoke("review", SHA)

        self.assertEqual(code, 0, output)
        self.assertEqual([start["model"] for start in self.orca.starts], ["claude-sonnet-5-5"])
        self.assertEqual(self.tracking.writes[-1]["legacy_base"], SHA)
