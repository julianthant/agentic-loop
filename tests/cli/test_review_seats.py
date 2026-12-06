from unittest.mock import patch

from fleet.orca import OrcaError
from tests.cli.test_review import CODER, SHA, CommandCase


class ReviewerSeatTest(CommandCase):
    def test_reviewer_skips_every_model_from_the_coders_route_history(self):
        coder = self.tracking.lease("coder")
        coder["session"]["route"] = "claude/claude-sonnet-5-5/medium"
        read = self.tracking.read

        def with_history(route):
            response = read(route)
            if route == "issues":
                response["data"]["leases"][0]["coder_routes"] = [CODER["route"], coder["session"]["route"]]
            return response

        self.tracking.accounts.append(self.tracking.accounts[0] | {
            "key": {"host": "mac", "agent": "antigravity", "account": "ag1"},
        })

        with patch.object(self.tracking, "read", with_history):
            code, output = self.invoke("review", SHA)

        self.assertEqual(code, 0, output)
        self.assertEqual([start["model"] for start in self.orca.starts], ["gemini-4-neon-high"])

    def test_inactive_dispatch_releases_a_fresh_reviewer_lease(self):
        self.assertEqual(self.invoke("review", SHA)[0], 0)
        first = self.tracking.lease("reviewer")["session"]["dispatch"]

        with patch.object(self.orca, "call", side_effect=OrcaError("dispatch inactive", code="dispatch_inactive")):
            code, output = self.invoke("review", SHA)

        self.assertEqual(code, 0, output)
        self.assertNotEqual(self.tracking.lease("reviewer")["session"]["dispatch"], first)

    def test_closed_reviewers_unrecorded_start_does_not_replay_an_orca_request(self):
        with patch.object(self.tracking, "write", side_effect=ConnectionError("receipt lost")):
            code, output = self.invoke("review", SHA)
        self.assertEqual(code, 1, output)
        self.assertIn("receipt lost", output)
        self.assertIsNone(self.tracking.lease("reviewer"))
        [first] = self.orca.starts
        self.tracking.accounts[1]["available"] = False
        self.tracking.accounts.append(self.tracking.accounts[0] | {
            "key": {"host": "mac", "agent": "antigravity", "account": "ag1"},
        })
        start_worker = self.orca.start_worker

        def start(**fields):
            if fields["request"] == first["request"]:
                raise OrcaError("request_mismatch", code="request_mismatch")
            return start_worker(**fields)

        def inspect(group, verb, *_args, **_kwargs):
            if (group, verb) == ("orchestration", "request-show"):
                return {"state": "completed", "method": "orchestration.workerStart",
                        "receipt": {"state": "running", "dispatchId": "ctx_reviewer1"}}
            if (group, verb) == ("orchestration", "worker-show"):
                return {"worker": {"state": "ready", "agentTerminalHandle": "pane-reviewer1"}}
            if (group, verb) == ("terminal", "show"):
                return {"terminal": {"connected": False}}
            self.fail(f"Unexpected Orca call {(group, verb)}")

        with patch.object(self.orca, "start_worker", start), patch.object(self.orca, "call", inspect):
            code, output = self.invoke("review", SHA)

        self.assertEqual(code, 0, output)
        self.assertNotEqual(self.orca.starts[-1]["request"], first["request"])
        self.assertEqual(self.tracking.lease("reviewer")["session"]["route"], "antigravity/gemini-4-neon-high/-")
