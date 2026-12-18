import json
import os
from unittest.mock import patch

from fleet.store import Decision, DecisionsStore
from tests.cli.controls_support import REPO, ControlsCase


class DecisionsAnswerTest(ControlsCase):
    def setUp(self):
        super().setUp()
        self.store = DecisionsStore(self.accounts.path)

    def answer(self, message_id, text="Use main"):
        return self.fleet("decisions", "answer", message_id, "--text", text)

    def test_an_answer_is_stored_for_the_loop_to_relay(self):
        self.store.add(Decision("msg_q1", "question", "ctx_worker", "Base?", "Which base?", 100))
        code, out, error = self.answer("msg_q1")
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(json.loads(out), {"answered": "msg_q1", "state": "answered"})
        [listed] = self.store.list_decisions()
        self.assertEqual(listed.answer, "Use main")

    def test_a_repeated_answer_keeps_the_first_and_succeeds(self):
        self.store.add(Decision("msg_q1", "question", "ctx_worker", "Base?", "Which base?", 100))
        self.answer("msg_q1")
        code, out, _ = self.answer("msg_q1", "Use staging")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["state"], "answered already")
        self.assertEqual(self.store.list_decisions()[0].answer, "Use main")

    def test_only_a_worker_question_can_be_answered(self):
        self.store.add(Decision(f"{REPO}#7:normal:fix:1", "stuck", REPO, "#7 stuck", "url", 100))
        code, out, error = self.answer(f"{REPO}#7:normal:fix:1")
        self.assertEqual((code, out), (1, ""))
        self.assertIn("not a worker question", error)
        self.assertIsNone(self.store.list_decisions()[0].answer)

    def test_an_unknown_question_is_refused(self):
        code, out, error = self.answer("msg_none")
        self.assertEqual((code, out), (1, ""))
        self.assertIn("no decision msg_none", error)

    def test_a_coder_cannot_answer_a_question(self):
        self.store.add(Decision("msg_q1", "question", "ctx_worker", "Base?", "Which base?", 100))
        with patch.dict(os.environ, {"FLEET_ROLE": "coder"}):
            code, _, error = self.answer("msg_q1")
        self.assertEqual(code, 1)
        self.assertIn("for the operator", error)
        self.assertIsNone(self.store.list_decisions()[0].answer)
