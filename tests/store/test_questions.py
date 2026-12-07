import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from fleet.store import LeaseSession, open_project


class QuestionStoreTest(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(directory) / "project.sqlite3"
        self.now = 1000
        self.store = self.enterContext(open_project(self.path, clock=lambda: self.now))
        self.session = LeaseSession("start", "pane-one", "host-one", "seat-one", "route-one", "normal")

    def add_lease(self, role="coder"):
        self.store.open_lease(42, role, repository="example/project", stage="coding", session=self.session)

    def rows(self):
        return {row["id"]: (row["dispatch"], row["answer"])
                for row in self.store._connection.execute("SELECT id, dispatch, answer FROM questions")}

    def lease(self):
        return next(lease for lease in self.store.list_leases() if lease.role == "coder")

    def test_an_answer_with_no_owning_lease_is_refused_until_the_owner_appears(self):
        self.assertFalse(self.store.hold_answer("msg_1", "dispatch:start", "Merge."))
        self.assertEqual(self.rows(), {})
        self.add_lease()
        self.assertTrue(self.store.hold_answer("msg_1", "dispatch:start", "Merge."))
        self.assertTrue(self.store.hold_answer("msg_1", "dispatch:start", "Merge."))
        self.assertEqual(self.rows(), {"msg_1": ("start", "Merge.")})

    def test_two_questions_on_one_lease_keep_their_own_answers(self):
        self.add_lease()
        self.add_lease("reviewer")
        self.assertEqual(self.store.open_question("msg_1", "start"), 1)
        self.assertEqual(self.store.open_question("msg_2", "pane-one"), 1)
        self.assertEqual(self.store.waiting_dispatches(), {"start"})
        self.assertTrue(self.store.hold_answer("msg_1", "start", "First."))
        self.assertTrue(self.store.hold_answer("msg_1", "start", "Overwrite?"))
        self.assertEqual(self.rows(), {"msg_1": ("start", "First."), "msg_2": ("start", None)})
        self.assertEqual(self.store.answered_leases(), {(42, "coder")})
        self.assertTrue(self.store.hold_answer("msg_2", "start", "Second."))
        self.assertEqual(self.store.waiting_dispatches(), set())

    def test_a_live_delivery_retires_only_its_question_and_renews_the_lease(self):
        self.add_lease()
        self.store.open_question("msg_1", "start")
        self.store.open_question("msg_2", "start")
        self.now = 1500
        self.assertEqual(self.store.question_delivered("msg_1", "dispatch:start"), 1)
        self.assertEqual((self.rows(), self.lease().updated_at), ({"msg_2": ("start", None)}, 1500))

    def test_a_local_ask_is_registered_before_its_receipt_and_renamed_after(self):
        self.add_lease()
        self.store.open_question("ask:1", "start")
        self.store.rename_question("ask:1", "msg_1")
        self.store.open_question("msg_1", "start")
        self.assertEqual(self.rows(), {"msg_1": ("start", None)})
        self.store.open_question("ask:2", "start")
        self.store.drop_question("ask:2")
        self.assertEqual(list(self.rows()), ["msg_1"])

    def test_a_launch_brief_is_frozen_and_only_its_answers_go_with_the_transfer(self):
        self.add_lease()
        old = self.lease()
        self.store.hold_answer("msg_1", "start", "First.")
        self.assertEqual(self.store.freeze_brief(old, "launch-1"), [("msg_1", "First.")])
        self.now = 1001
        self.store.hold_answer("msg_2", "start", "Late.")
        self.assertEqual(self.store.freeze_brief(old, "launch-1"), [("msg_1", "First.")])
        self.store.bind_launch("launch-1", "next")
        self.assertTrue(self.store.restart_session(old, replace(self.session, dispatch="next", terminal="pane-two")))
        self.assertEqual(self.rows(), {"msg_2": ("start", "Late.")})
        self.assertEqual(self.store.late_answers(), [("msg_2", 42, "coder", "Late.")])
        self.assertEqual(self.store.answered_leases(), set())

    def test_a_failed_transfer_acknowledges_nothing_and_the_next_launch_takes_the_answers(self):
        self.add_lease()
        old = self.lease()
        self.store.hold_answer("msg_1", "start", "First.")
        self.store.freeze_brief(old, "launch-1")
        self.store.bind_launch("launch-1", "refused")
        self.assertTrue(self.store.restart_session(old, replace(self.session, dispatch="other")))
        self.assertFalse(self.store.restart_session(old, replace(self.session, dispatch="refused")))
        self.assertEqual(self.rows(), {"msg_1": ("start", "First.")})
        self.assertEqual(self.store.freeze_brief(self.lease(), "launch-2"), [("msg_1", "First.")])

    def test_releasing_the_lease_cancels_its_questions(self):
        self.add_lease()
        self.store.open_question("msg_1", "start")
        self.store.hold_answer("msg_2", "start", "Merge.")
        self.store.delete_lease(42, "coder")
        self.assertEqual(self.rows(), {})


class QuestionHoldStoreTest(unittest.TestCase):
    setUp = QuestionStoreTest.setUp
    add_lease = QuestionStoreTest.add_lease

    def owner(self, **changes):
        return {"dispatch": "start", "terminal": "pane-one"} | changes

    def test_a_hold_follows_its_question_across_transfer_and_retires_only_after_restore(self):
        self.add_lease()
        self.assertIsNone(self.store.link_hold(42, "msg_1"))
        self.store.open_question("msg_1", "start")
        self.assertIsNone(self.store.link_hold(41, "msg_1"))
        self.assertEqual(self.store.link_hold(42, "msg_1"), "coder")
        self.assertFalse(self.store.hold_resolved_for(42, "coder", **self.owner()))
        self.store.hold_answer("msg_1", "start", "Merge.")
        self.assertFalse(self.store.hold_resolved_for(42, "coder", **self.owner()))
        self.store.replace_session(42, "coder", replace(self.session, dispatch="next", terminal="pane-two"))
        self.store.question_delivered("msg_1", "next")
        successor = self.owner(dispatch="next", terminal="pane-two")
        self.assertFalse(self.store.hold_resolved_for(42, "coder", **self.owner()))
        self.assertFalse(self.store.hold_resolved_for(42, "reviewer", **successor))
        self.assertTrue(self.store.hold_resolved_for(42, "coder", **successor))
        self.assertFalse(self.store.retire_hold(42, "msg_1"))
        self.store.restore_hold(42, "msg_1")
        self.assertFalse(self.store.retire_hold(42, "msg_other"))
        self.assertTrue(self.store.retire_hold(42, "msg_1"))
        self.assertIsNone(self.store.hold_resolved_for(42, "coder", **successor))

    def test_a_release_fence_refuses_a_new_link_and_a_new_link_refuses_an_unknowing_release(self):
        self.add_lease()
        [lease] = self.store.list_leases()
        self.store.open_question("msg_1", "start")
        self.assertTrue(self.store.fence_release(lease, known=False))
        self.assertIsNone(self.store.link_hold(42, "msg_1"))
        self.store.unfence_release(lease)
        self.assertEqual(self.store.link_hold(42, "msg_1"), "coder")
        self.assertFalse(self.store.fence_release(lease, known=False))
        self.assertTrue(self.store.fence_release(lease, known=True))

    def test_a_released_lease_and_a_finished_release_cancel_only_older_links(self):
        self.add_lease()
        self.store.open_question("msg_1", "start")
        self.store.link_hold(42, "msg_1")
        self.store.delete_lease(42, "coder")
        self.assertEqual(self.store.question_holds(), {})
        self.add_lease()
        self.store.open_question("msg_2", "start")
        self.store.link_hold(42, "msg_2")
        operation = self.store.begin_release(42, "op", "Waiting", [])
        self.assertEqual(self.store.begin_release(42, "other", "Waiting", []), operation)
        self.store.release_step_done(42, "op", "comment")
        self.store.release_step_done(42, "op", "comment")
        self.assertEqual(self.store.release_operation(42)["done"], ["comment"])
        self.store.finish_release(42, "op")
        self.assertEqual((self.store.question_holds(), self.store.release_operation(42)), ({}, None))
        self.store.begin_release(42, "next", "Waiting", [])
        self.now += 1
        self.store.open_question("msg_3", "start")
        self.store.link_hold(42, "msg_3")
        self.store.finish_release(42, "next")
        self.assertEqual(self.store.question_holds(), {42: "coder"})
