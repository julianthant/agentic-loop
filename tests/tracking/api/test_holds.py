from unittest import TestCase

from fleet.github.cards import CardFieldError
from fleet.store import Decision, open_project
from tests.tracking.api import test_api

LEASES = "/api/leases?repo=team/project&number=7"
CARDS = "/api/cards?repo=team/project&number=7"
SESSION = {key: f"sample-{key}" for key in ("dispatch", "terminal", "host", "account", "route", "tier")}
OWNER = {"dispatch": "sample-dispatch", "terminal": "sample-terminal"}
HOLD = {"field": "stage", "value": "Needs you"}


class QuestionHoldTest(TestCase):
    setUp = test_api.TrackingHTTPTest.setUp
    request = test_api.TrackingHTTPTest.request

    def open_lease(self):
        status, _ = self.request(LEASES, {"role": "coder", "action": "open", "stage": "Coding", "session": SESSION})
        self.assertEqual(status, 200)

    def store(self):
        return open_project(self.tracking.project("team/project").database)

    def holds(self):
        with self.store() as store:
            return store.question_holds()

    def ask(self, question="msg_1"):
        with self.store() as store:
            self.assertTrue(store.open_question(question, OWNER["dispatch"]))

    def deliver(self, question="msg_1"):
        with self.store() as store:
            store.question_delivered(question, OWNER["dispatch"])

    def resume(self, **owner):
        return self.request(CARDS, {"field": "stage", "value": "Coding",
                                    "owner": {"role": "coder", **OWNER, **owner}})[0]

    def test_a_remote_ask_registers_its_wait_before_the_send_and_takes_the_sent_id(self):
        self.open_lease()
        ask = {"role": "coder", "action": "ask", **OWNER, "question": "ask:one"}
        self.assertEqual(self.request(LEASES, ask), (200, {"question": "ask:one", "open": True}))
        with self.store() as store:
            self.assertEqual(store.waiting_dispatches(), {"sample-dispatch"})
        self.assertEqual(self.request(LEASES, ask | {"terminal": "other"})[0], 409)
        self.assertEqual(self.request(LEASES, ask | {"question": "msg_9"})[0], 400)
        self.assertEqual(self.request(LEASES, ask | {"action": "asked", "sent": "msg_1"})[0], 200)
        with self.store() as store:
            self.assertEqual([row["id"] for row in store._connection.execute("SELECT id FROM questions")], ["msg_1"])
        self.request(LEASES, ask | {"question": "ask:two"})
        self.assertEqual(self.request(LEASES, ask | {"question": "ask:two", "action": "asked", "sent": None})[0], 200)
        with self.store() as store:
            self.assertEqual([row["id"] for row in store._connection.execute("SELECT id FROM questions")], ["msg_1"])

    def test_a_question_linked_hold_is_cleared_only_by_its_askers_track_after_the_answer(self):
        self.open_lease()
        self.assertEqual(self.request(CARDS, HOLD | {"question": "msg_1"})[0], 404)
        self.ask()
        self.assertEqual(self.request(CARDS, HOLD | {"question": "msg_1"})[0], 200)
        self.assertEqual(self.holds(), {7: "coder"})
        self.assertEqual(self.request(CARDS, {"field": "step", "value": "Waiting for the operator"})[0], 200)
        self.assertEqual(self.resume(), 200)
        self.assertEqual(self.holds(), {7: "coder"})
        self.deliver()
        self.assertEqual(self.resume(terminal="someone-else"), 200)
        self.assertEqual(self.holds(), {7: "coder"})
        self.card_writer_fails = True
        self.tracking.card_writer = self.failing_writer
        self.assertEqual(self.resume(), 400)
        self.assertEqual(self.holds(), {7: "coder"})
        self.assertEqual(self.resume(), 200)
        self.assertEqual(self.holds(), {})
        self.assertEqual(self.card_writes[-1][1:], ("stage", "Coding"))

    def failing_writer(self, *args):
        if self.card_writer_fails:
            self.card_writer_fails = False
            raise CardFieldError("transient")
        self.card_writes.append(args)

    def test_an_operator_hold_without_a_question_replaces_the_link(self):
        self.open_lease()
        self.ask()
        self.request(CARDS, HOLD | {"question": "msg_1"})
        self.assertEqual(self.request(CARDS, HOLD)[0], 200)
        self.assertEqual(self.holds(), {})

    def test_the_forwarded_message_id_links_the_original_question(self):
        self.open_lease()
        self.ask("msg_original")
        self.tracking.decisions.add(Decision("msg_original", "question", "sample-terminal", "Question", "Merge?", 1.0))
        self.tracking.decisions.mark_forwarded("msg_original", "msg_forward")
        self.assertEqual(self.request(CARDS, HOLD | {"question": "msg_forward"})[0], 200)
        self.assertEqual(self.holds(), {7: "coder"})

    def test_link_and_owner_fields_are_validated(self):
        for body in (HOLD | {"question": ""}, {"field": "stage", "value": "Coding", "question": "msg_1"},
                     {"field": "step", "value": "x", "owner": {"role": "coder", **OWNER}},
                     HOLD | {"owner": {"role": "coder", **OWNER}},
                     {"field": "stage", "value": "Coding", "owner": OWNER},
                     HOLD | {"question": "msg_1", "owner": {"role": "coder", **OWNER}}):
            with self.subTest(body=body):
                self.assertEqual(self.request(CARDS, body)[0], 400)
