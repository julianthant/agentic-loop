from unittest import TestCase

from fleet.store import Decision
from tests.tracking.api import test_attention
from tests.tracking.api.test_attention import REPO


class WorkerQuestionAttentionTest(TestCase):
    setUp = test_attention.AttentionTest.setUp
    ask = test_attention.AttentionTest.ask
    attention = test_attention.AttentionTest.attention

    def test_an_open_worker_question_is_an_operator_decision_with_its_text(self):
        self.row["labels"] = []
        self.card.clear()
        self.card["id"] = "card"
        self.ask("first")
        self.assertEqual(self.attention(), {"state": "operator", "decisions": [{"id": "first", "text": "first?"}],
                                            "blockers": [], "delivery": None})
        self.tracking.decisions.answer_question("first", "Proceed")
        self.assertEqual((self.attention()["state"], self.attention()["decisions"]), ("answered", []))

    def test_a_worker_stop_is_a_notice_and_asks_nothing(self):
        self.row["labels"] = []
        self.card.clear()
        self.card["id"] = "card"
        self.store.open_question("stop", "worker")
        self.tracking.decisions.add(Decision("stop", "stop", "dispatch:worker", "Stopped", "Worker stopped", 100))
        self.assertIsNone(self.tracking.read("issues", REPO, 7)["data"]["waiting"])
        self.assertEqual((self.attention()["state"], self.attention()["decisions"]), ("none", []))
