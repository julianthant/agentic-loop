from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from fleet.store import LeaseSession, open_project
from tests.cli import test_review


class ReviewCustodyTest(test_review.CommandCase):
    def test_replacing_a_settled_reviewer_waits_for_its_inflight_answer(self):
        sha = test_review.SHA
        self.assertEqual(self.invoke("review", sha)[0], 0)
        recorded = self.tracking.lease("reviewer")
        successor = LeaseSession(**recorded["session"])
        predecessor = replace(successor, dispatch="ctx_predecessor", terminal="term_predecessor")
        database = Path(self.config) / "project.sqlite3"
        with open_project(database) as store:
            store.open_lease(14, "reviewer", repository=test_review.REPO, stage="Reviewing", session=predecessor)
            store.hold_answer("msg_answer", predecessor.dispatch, "Continue with the review.")
            store.replace_session(14, "reviewer", successor, previously=predecessor)
            self.assertIsNotNone(store.take_late("msg_answer"))

        def worker_state(group, verb, *args):
            if (group, verb) == ("orchestration", "worker-show"):
                return {"worker": {"state": "stopped"}}
            return {}

        with patch.object(self.orca, "call", worker_state):
            code, output = self.invoke("review", sha)

        self.assertTrue(code, output)
        self.assertIn("unsettled question delivery", output)
        self.assertIs(self.tracking.lease("reviewer"), recorded)
        self.assertEqual(len(self.orca.starts), 1)
        self.assertFalse(any(write["action"] == "delete" for write in self.tracking.writes))
