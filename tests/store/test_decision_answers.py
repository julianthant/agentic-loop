from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from fleet.store import Decision, DecisionsStore


class DecisionAnswersTest(TestCase):
    def setUp(self):
        self.store = DecisionsStore(Path(self.enterContext(TemporaryDirectory())) / "accounts.sqlite3")

    def test_an_answer_is_stored_once_and_only_for_a_question(self):
        self.store.add(Decision("q1", "question", "ctx_worker", "Base?", "Which base?", 1))
        self.store.add(Decision("s1", "failed report", "ctx_worker", "Failed", "It broke", 1))
        self.assertEqual(self.store.answer_question("q1", "Use main"), "answered")
        self.assertEqual(self.store.answer_question("q1", "Use staging"), "answered already")
        self.assertEqual(self.store.answer_question("s1", "Retry"), "failed report")
        self.assertIsNone(self.store.answer_question("none", "Retry"))
        answers = {row.message_id: row.answer for row in self.store.list_decisions()}
        self.assertEqual(answers, {"q1": "Use main", "s1": None})
