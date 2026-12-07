from unittest.mock import patch

from fleet.orca import OrcaError
from tests.cli.test_review import SHA, CommandCase


class ReviewAttemptCommandTest(CommandCase):
    def attempts(self):
        return [(body["action"], body["request"]) for body in self.tracking.writes
                if body.get("action") in ("claim", "unclaim")]

    def failing_start(self, *, refused, lands):
        original, failed = self.orca.start_worker, []

        def start(**launch):
            if failed:
                return original(**launch)
            failed.append(True)
            if lands:
                original(**launch)
            else:
                launch["before_start"]()
            error = OrcaError("start_worker failed", None if refused else "outcome_unknown")
            error.refused = refused
            raise error
        return patch.object(self.orca, "start_worker", side_effect=start)

    def test_a_proven_refusal_releases_the_claim_it_took(self):
        with self.failing_start(refused=True, lands=False):
            code, output = self.invoke("review", SHA)
        self.assertNotEqual(code, 0, output)
        [(_, request)] = [entry for entry in self.attempts() if entry[0] == "claim"]
        self.assertEqual(self.attempts(), [("claim", request), ("unclaim", request)])
        self.assertIsNone(self.tracking.lease("reviewer"))

    def test_a_lost_start_reply_keeps_the_claim_and_the_retry_binds_the_same_worker(self):
        with self.failing_start(refused=False, lands=True):
            self.assertNotEqual(self.invoke("review", SHA)[0], 0)
            code, output = self.invoke("review", SHA)
        self.assertEqual(code, 0, output)
        requests = {request for _, request in self.attempts()}
        self.assertEqual(([action for action, _ in self.attempts()], len(requests)), (["claim", "claim"], 1))
        row = self.tracking.lease("reviewer")
        self.assertEqual(row["session"]["dispatch"], "ctx_reviewer1")
        [opened] = [body for body in self.tracking.writes if body.get("action") == "open" and body["role"] == "reviewer"]
        self.assertEqual(opened["attempt"], requests.pop())
