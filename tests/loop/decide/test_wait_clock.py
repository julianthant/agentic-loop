import unittest
from dataclasses import replace

from fleet.loop.decide.wait_clock import Question, Waiting, Wake, clocked, settle_reason, wait_wake, wake_text
from fleet.store import Lease, LeaseSession

NOW = 100_000
MINUTE = 60
OPERATOR = "Waiting on: operator to choose a window"


def lease(**fields):
    return Lease(**{
        "issue": 1, "role": "coder", "repository": "example/project", "stage": "Coding", "commit": None,
        "session": LeaseSession("dispatch-one", "pane-one", "host-one", "seat-one", "route-one", "normal"),
        "restarts": 0, "started_at": NOW, "updated_at": NOW, "prompted_at": None, "age_seconds": 0, **fields})


def asked(name, minutes, text="#1: A or B?"):
    return Question(name, NOW - minutes * MINUTE, text)


class WaitClockTest(unittest.TestCase):
    def wake(self, minutes=30, **fields):
        return wait_wake(Waiting(**{"lease": lease(), **fields}), NOW, minutes)

    def test_the_oldest_overdue_question_keys_one_wake_for_every_overdue_question(self):
        wake = self.wake(questions=(asked("msg_new", 5), asked("msg_mid", 30), asked("msg_old", 90)))
        self.assertEqual(wake, Wake(1, "question:msg_old", ("msg_old", "msg_mid"), None))

    def test_a_question_inside_the_window_keeps_the_coder_waiting(self):
        self.assertIsNone(self.wake(questions=(asked("msg_q", 29),)))
        self.assertIsNone(self.wake(questions=(asked("msg_q", 29),), operator_wait=OPERATOR, since=NOW - 90 * MINUTE))

    def test_zero_minutes_turns_the_clock_off(self):
        self.assertIsNone(self.wake(0, questions=(asked("msg_q", 900),)))
        self.assertIsNone(self.wake(0, operator_wait=OPERATOR, since=NOW - 900 * MINUTE))

    def test_an_exited_coder_gets_no_wake(self):
        gone = lease(harness={"confirmed_exit": True})
        self.assertIsNone(self.wake(lease=gone, questions=(asked("msg_q", 90),)))

    def test_an_operator_wait_without_a_question_wakes_once_per_recorded_step(self):
        waiting = lease(harness={"step": {"id": "step-1", "text": OPERATOR, "at": NOW - 31 * MINUTE}})
        self.assertEqual(self.wake(lease=waiting, operator_wait=OPERATOR, since=NOW - 31 * MINUTE),
                         Wake(1, "step:step-1", (), OPERATOR))
        self.assertIsNone(self.wake(lease=waiting, operator_wait=OPERATOR, since=NOW - 29 * MINUTE))
        self.assertIsNone(self.wake(lease=waiting, operator_wait=OPERATOR))
        marked = replace(waiting, harness=waiting.harness | {"wait_clock": {"park": "step-1", "reason": OPERATOR}})
        self.assertTrue(clocked(marked, OPERATOR))
        self.assertIsNone(self.wake(lease=marked, operator_wait=OPERATOR, since=NOW - 31 * MINUTE))

    def test_a_marker_from_an_earlier_step_or_reason_does_not_cover_the_current_wait(self):
        marker = {"wait_clock": {"park": "step-1", "reason": OPERATOR}}
        moved = lease(harness={"step": {"id": "step-2", "text": OPERATOR, "at": NOW}} | marker)
        self.assertFalse(clocked(moved, OPERATOR))
        self.assertFalse(clocked(lease(harness={"step": {"id": "step-1"}} | marker), "Waiting on: operator approval"))
        self.assertFalse(clocked(lease(), OPERATOR))

    def test_an_answer_wake_in_flight_holds_the_operator_wait_clock(self):
        answered = lease(wake={"id": 1, "state": "pending", "sent_at": None})
        self.assertIsNone(self.wake(lease=answered, operator_wait=OPERATOR, since=NOW - 90 * MINUTE))

    def test_an_overdue_question_carries_the_operator_wait_it_ends(self):
        wake = self.wake(questions=(asked("msg_q", 31),), operator_wait=OPERATOR, since=NOW - 31 * MINUTE)
        self.assertEqual(wake, Wake(1, "question:msg_q", ("msg_q",), OPERATOR))

    def test_the_four_person_only_cases_are_exempt(self):
        for text in ("operator sign-in: approve the Duo push", "Operator live run on the real data set",
                     "needs an operator production release", "operator preview of the new dashboard"):
            with self.subTest(text=text):
                self.assertIsNone(self.wake(questions=(asked("msg_q", 90, f"#1: {text}"),)))
                wait = f"Waiting on: {text}"
                self.assertIsNone(self.wake(operator_wait=wait, since=NOW - 90 * MINUTE))
                self.assertIsNone(self.wake(questions=(asked("msg_other", 90),), operator_wait=wait,
                                            since=NOW - 90 * MINUTE))

    def test_ordinary_operator_wording_is_not_exempt(self):
        for text in ("operator to pick the sign-in copy", "operator: is the release note right?", "approval",
                     "operator to choose the preview host"):
            with self.subTest(text=text):
                self.assertIsNotNone(self.wake(operator_wait=f"Waiting on: {text}", since=NOW - 90 * MINUTE))

    def test_waits_on_tickets_ci_review_base_and_custody_are_exempt(self):
        self.assertIsNone(self.wake(questions=(asked("msg_q", 90),), other_wait=True))
        self.assertIsNone(self.wake(operator_wait=OPERATOR, since=NOW - 90 * MINUTE, other_wait=True))

    def test_the_wake_text_is_fixed(self):
        self.assertEqual(wake_text(30), (
            "No answer arrived in 30 minutes. Proceed on your own recommendation and record the decision and its "
            "reason in progress.md. Run fleet track to set your card's step to the work you resume. Ask again only "
            "for a sign-in, a live run on real data, a production release or a preview a person must look at, and "
            "name it in the question or the wait as operator sign-in, operator live run, operator production release "
            "or operator preview."))
        self.assertTrue(wake_text(1).startswith("No answer arrived in 1 minute. "))
        self.assertEqual(settle_reason(30), "no answer in 30 minutes; the coder proceeds on its own recommendation")
