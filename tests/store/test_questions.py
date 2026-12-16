import json
import tempfile
import unittest
import unittest.mock
from dataclasses import replace
from pathlib import Path

from fleet.store import Decision, DecisionsStore, LeaseSession, open_project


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

    def test_each_late_delivery_on_an_idle_turn_keeps_its_own_prompt(self):
        self.add_lease()
        for question in ("msg_1", "msg_2"):
            self.store.hold_answer(question, "start", "Merge.")
        self.store.restart_session(self.lease(), replace(self.session, dispatch="next", terminal="pane-two"))
        self.store.update_lease(42, "coder", dispatch="next", terminal="pane-two", event={"kind": "stop"})
        for question in ("msg_1", "msg_2"):
            self.assertIsNotNone(self.store.take_late(question))
            self.assertTrue(self.store.settle_late(question, "next"))
        for question in ("msg_1", "msg_2"):
            token = self.store.claim_answer_prompt(self.lease())
            self.assertIsNotNone(token)
            self.store.finish_answer_prompt(token, sent=True)
        self.assertIsNone(self.store.claim_answer_prompt(self.lease()))
        self.assertFalse(self.store.settle_late("msg_1", "next"))
        self.assertIsNone(self.store.claim_answer_prompt(self.lease()))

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

    def test_deleting_a_lease_releases_its_replacement_custody(self):
        self.add_lease()
        self.store.freeze_brief(self.lease(), "handoff")
        self.store.delete_lease(42, "coder")
        self.assertIsNone(self.store.replacement_request("start"))
        self.add_lease()
        self.store.hold_answer("msg_1", "start", "New answer.")
        self.assertEqual(self.store.freeze_brief(self.lease(), "handoff"), [("msg_1", "New answer.")])

    def test_releasing_the_lease_cancels_its_questions(self):
        self.add_lease()
        self.store.open_question("msg_1", "start")
        self.store.hold_answer("msg_2", "start", "Merge.")
        self.store.delete_lease(42, "coder")
        self.assertEqual(self.rows(), {})


class QuestionHoldStoreTest(unittest.TestCase):
    setUp = QuestionStoreTest.setUp
    add_lease = QuestionStoreTest.add_lease
    rows = QuestionStoreTest.rows

    def owner(self, **changes):
        return {"dispatch": "start", "terminal": "pane-one"} | changes

    def link(self, question, issue=42):
        op = self.store.begin_link(issue, question)
        if op is not None:
            self.store.settle_hold(issue, op, True)
        return op

    def owner_question(self):
        hold = self.store.hold(42)
        return None if hold is None else (hold["kind"], hold["question"])

    def test_a_hold_follows_its_question_across_transfer_and_retires_only_after_the_same_sessions_stage(self):
        self.add_lease()
        self.assertIsNone(self.link("msg_1"))
        self.store.open_question("msg_1", "start")
        self.assertIsNone(self.link("msg_1", issue=41))
        op = self.link("msg_1")
        self.assertEqual(self.store.hold_state(42, "coder", **self.owner()), "held")
        self.store.replace_session(42, "coder", replace(self.session, dispatch="next", terminal="pane-two"))
        self.store.question_delivered("msg_1", "next")
        successor = self.owner(dispatch="next", terminal="pane-two")
        self.assertEqual(self.store.hold_state(42, "coder", **self.owner()), "held")
        self.assertEqual(self.store.hold_state(42, "reviewer", **successor), "held")
        self.assertEqual(self.store.hold_state(42, "coder", **successor), "resolved")
        self.assertFalse(self.store.retire_hold(42, op, role="coder", **successor))
        self.store.restore_hold(42, op, **successor)
        self.store.replace_session(42, "coder", replace(self.session, dispatch="third", terminal="pane-three"))
        self.assertFalse(self.store.retire_hold(42, op, role="coder", dispatch="third", terminal="pane-three"))
        self.store.replace_session(42, "coder", replace(self.session, dispatch="next", terminal="pane-two"))
        self.assertTrue(self.store.retire_hold(42, op, role="coder", **successor))
        self.assertIsNone(self.store.hold_state(42, "coder", **successor))

    def test_writes_in_flight_never_hide_or_transfer_the_confirmed_owner(self):
        self.add_lease()
        for question in ("msg_1", "msg_2"):
            self.store.open_question(question, "start")
        uncertain = self.store.begin_link(42, "msg_1")
        self.store.settle_hold(42, uncertain, None)
        operator = self.store.begin_operator_hold(42)
        self.assertEqual(self.store.question_holds(), {42: "coder"})
        self.store.settle_hold(42, operator, False)
        self.assertEqual(self.store.question_holds(), {42: "coder"})
        self.assertEqual(self.store.hold_state(42, "coder", **self.owner()), "unsettled")
        self.assertEqual(self.store.begin_link(42, "msg_1"), uncertain)
        self.store.question_delivered("msg_1", "start")
        self.assertEqual(self.store.begin_link(42, "msg_1"), uncertain)
        self.store.settle_hold(42, uncertain, True)
        self.assertEqual(self.owner_question(), ("question", "msg_1"))
        operator = self.store.begin_operator_hold(42)
        self.store.settle_hold(42, operator, True)
        self.assertEqual((self.owner_question(), self.store.question_holds()), (("operator", None), {}))
        pending = self.store.begin_link(42, "msg_2")
        self.assertEqual(self.store.question_holds(), {})
        self.store.settle_hold(42, pending, True)
        self.assertEqual(self.store.question_holds(), {42: "coder"})

    def test_a_cancelled_lease_drops_its_in_flight_links_and_a_late_outcome_changes_nothing(self):
        self.add_lease()
        self.store.open_question("msg_1", "start")
        op = self.store.begin_link(42, "msg_1")
        self.store.delete_lease(42, "coder")
        self.assertFalse(self.store.settle_hold(42, op, True))
        self.assertFalse(self.store.settle_hold(42, op, False))
        self.assertEqual((self.store.hold(42), self.store.hold_operations(42)), (None, []))
        self.add_lease()
        self.assertEqual(self.store.question_holds(), {})

    def test_a_hold_binds_only_a_confirmed_question(self):
        self.add_lease()
        self.store.open_question("ask:1", "start")
        self.assertIsNone(self.link("ask:1"))

    def test_a_provisional_wait_is_cleared_only_by_its_own_receipt(self):
        self.add_lease()
        self.store.open_question("ask:1", "start")
        self.store.open_question("ask:2", "start")
        self.store.open_question("msg_1", "start")
        self.store.rename_question("ask:1", "msg_1")
        self.store.question_delivered("msg_1", "start")
        self.assertEqual(set(self.rows()), {"ask:2"})
        self.assertEqual(self.store.waiting_dispatches(), {"start"})

    def test_an_owned_receipt_admits_and_finishes_only_for_its_exact_session(self):
        self.add_lease()
        owner = self.owner()
        self.assertFalse(self.store.open_owned_question("ask:1", 42, "coder", **self.owner(terminal="other")))
        self.assertTrue(self.store.open_owned_question("ask:1", 42, "coder", **owner))
        self.assertTrue(self.store.open_owned_question("ask:1", 42, "coder", **owner))
        self.store.open_question("msg_9", "start")
        self.assertFalse(self.store.open_owned_question("msg_9", 42, "coder", **owner))
        self.assertFalse(self.store.finish_owned_question("ask:1", 42, "coder", "start", "other", "msg_1"))
        self.assertFalse(self.store.finish_owned_question("ask:1", 42, "reviewer", "start", "pane-one", "msg_1"))
        self.assertIn("ask:1", self.rows())
        self.assertTrue(self.store.finish_owned_question("ask:1", 42, "coder", "start", "pane-one", "msg_1"))
        self.assertEqual(set(self.rows()), {"msg_1", "msg_9"})

    def test_a_release_fence_refuses_new_links_until_released_or_abandoned(self):
        self.add_lease()
        [lease] = self.store.list_leases()
        self.store.open_question("msg_1", "start")
        self.assertFalse(self.store.fence_release(replace(lease, session=replace(lease.session, terminal="x")), "hold"))
        self.assertFalse(self.store.fence_release(lease, None))
        self.assertTrue(self.store.fence_release(lease, "needs you"))
        self.assertIsNone(self.link("msg_1"))
        with self.store._connection:
            self.store._connection.execute("UPDATE release_fences SET pid = ?", (2**22 + 12345,))
        with unittest.mock.patch("fleet.store.questions.kill", side_effect=ProcessLookupError):
            self.assertIsNotNone(self.link("msg_1"))
        self.assertFalse(self.store.fence_release(lease, "needs you"))
        self.assertTrue(self.store.fence_release(lease, "hold"))
        self.store.unfence_release(lease)
        self.store.replace_session(42, "coder", replace(self.session, dispatch="next", terminal="pane-two"))
        with self.store._connection:
            self.store._connection.execute("INSERT INTO release_fences VALUES (42, 'coder', 'start', 'pane-one', 1)")
        self.store.open_question("msg_2", "next")
        self.assertIsNotNone(self.link("msg_2"))

    def test_a_finished_release_cancels_exactly_the_hold_operations_it_journaled(self):
        self.add_lease()
        self.store.open_question("msg_1", "start")
        uncertain = self.store.begin_link(42, "msg_1")
        self.store.begin_release(42, "op", "Waiting", [], None)
        self.store.settle_hold(42, uncertain, True)
        newer = self.store.begin_operator_hold(42)
        self.store.finish_release("op")
        self.assertEqual((self.store.hold(42), [row["id"] for row in self.store.hold_operations(42)]), (None, [newer]))
        self.assertTrue(self.store.release_receipt("op")["finished"])
        operator = self.store.begin_operator_hold(42)
        self.store.begin_release(42, "lease-free", "Waiting", [], None)
        self.store.finish_release("lease-free")
        self.assertEqual(self.store.hold_operations(42), [])
        self.assertIsNotNone(operator)


class SettleStrandedTest(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.store = DecisionsStore(Path(directory) / "accounts.sqlite3")

    def journal(self, message_id, thread):
        with self.store._connect() as connection:
            connection.execute("INSERT INTO mail_journal (id, message) VALUES (?, ?)",
                               (message_id, json.dumps({"thread_id": thread})))

    def journaled(self):
        with self.store._connect(write=False) as connection:
            return {row["id"] for row in connection.execute("SELECT id FROM mail_journal")}

    def settle(self, answer):
        self.store.add(Decision("q", "stop", "ctx", "#1: s", "s", 1, forward_id="fwd", answer=answer))
        self.journal("fwd", "other")
        return self.store.settle_stranded({"q": "fwd"})["q"]

    def test_a_held_row_settles_without_superseding_its_forward(self):
        self.assertEqual(self.settle("held")[1], False)
        self.assertIn("fwd", self.journaled())

    def test_a_stored_answer_supersedes_its_forward(self):
        self.assertEqual(self.settle("continue")[1], True)
        self.assertNotIn("fwd", self.journaled())
