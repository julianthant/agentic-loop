from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from fleet.store import LeaseSession, open_project
from tests.cli import test_review


class ReviewCustodyTest(test_review.CommandCase):
    def test_answer_committed_at_reviewer_replacement_survives(self):
        sha = test_review.SHA
        self.assertEqual(self.invoke("review", sha)[0], 0)
        outgoing = LeaseSession(**self.tracking.lease("reviewer")["session"])
        database = Path(self.config) / "project.sqlite3"
        with open_project(database) as store:
            store.open_lease(14, "reviewer", repository=test_review.REPO, stage="Reviewing", session=outgoing)
        write = self.tracking.write

        def settle_then_write(body):
            if body["role"] == "reviewer" and body["action"] in ("delete", "replace"):
                with open_project(database) as store:
                    self.assertTrue(store.hold_answer("msg_late", outgoing.dispatch, "Continue the review."))
                    if body["action"] == "delete":
                        store.delete_lease(14, "reviewer", session=outgoing)
                    else:
                        store.replace_session(14, "reviewer", LeaseSession(**body["session"]), previously=outgoing)
            return write(body)

        with (patch.object(self.orca, "call", return_value={"worker": {"state": "stopped"}}),
              patch.object(self.tracking, "write", settle_then_write)):
            code, output = self.invoke("review", sha)

        self.assertEqual(code, 0, output)
        self.assertNotEqual(self.tracking.lease("reviewer")["session"]["dispatch"], outgoing.dispatch)
        with open_project(database) as store:
            self.assertEqual(store.late_answers(), [("msg_late", 14, "reviewer", "Continue the review.")])
        self.assertFalse(any(write["action"] == "delete" for write in self.tracking.writes))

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
