import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from fleet.store import LeaseSession, open_project, wait_clock


class WaitClockStoreTest(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.now = 1000
        self.store = self.enterContext(open_project(Path(directory) / "project.sqlite3", clock=lambda: self.now))
        self.session = LeaseSession("start", "pane-one", "host-one", "seat-one", "route-one", "normal")
        self.store.open_lease(42, "coder", repository="example/project", stage="Coding", session=self.session)

    def lease(self):
        return next(lease for lease in self.store.list_leases() if lease.role == "coder")

    def test_open_questions_lists_each_coders_unanswered_questions_with_their_ages(self):
        reviewer = replace(self.session, dispatch="review", terminal="pane-two")
        self.store.open_lease(42, "reviewer", repository="example/project", stage="Review", session=reviewer)
        self.assertTrue(self.store.open_question("msg_1", "start"))
        self.now = 1100
        self.assertTrue(self.store.open_question("msg_2", "start"))
        self.assertTrue(self.store.open_question("msg_3", "start"))
        self.assertTrue(self.store.open_question("msg_r", "review"))
        self.assertTrue(self.store.open_owned_question("ask:pending", 42, "coder", dispatch="start", terminal="pane-one"))
        self.assertTrue(self.store.hold_answer("msg_3", "start", "Merge."))
        self.assertEqual(wait_clock.open_questions(self.store), {42: {"msg_1": 1000, "msg_2": 1100}})

    def test_a_question_of_a_replaced_session_is_not_open_for_its_successor(self):
        self.assertTrue(self.store.open_question("msg_1", "start"))
        self.assertTrue(self.store.restart_session(self.lease(), replace(self.session, dispatch="next")))
        self.assertEqual(wait_clock.open_questions(self.store), {})

    def test_woken_stamps_the_wake_as_the_prompt_and_marks_the_recorded_wait(self):
        self.store.note_step(42, "coder", "start", "pane-one", "Waiting on: operator")
        lease = self.lease()
        self.now = 1500
        self.assertTrue(wait_clock.woken(self.store, lease, "Waiting on: operator"))
        marked = self.lease()
        self.assertEqual((marked.updated_at, marked.prompted_at), (1500, 1500))
        self.assertEqual(marked.harness["wait_clock"], {"park": lease.park_id, "reason": "Waiting on: operator"})
        self.assertEqual(marked.harness["step"], lease.harness["step"])
        self.store.update_lease(42, "coder", dispatch="start", terminal="pane-one", event={"kind": "stop"})
        self.assertEqual(self.lease().harness["wait_clock"]["park"], lease.park_id)

    def test_woken_without_a_wait_leaves_no_marker_and_skips_a_replaced_session(self):
        lease = self.lease()
        self.assertTrue(wait_clock.woken(self.store, lease, None))
        self.assertNotIn("wait_clock", self.lease().harness or {})
        self.assertTrue(self.store.restart_session(self.lease(), replace(self.session, dispatch="next")))
        self.assertFalse(wait_clock.woken(self.store, lease, "Waiting on: operator"))
        self.assertNotIn("wait_clock", self.lease().harness or {})
