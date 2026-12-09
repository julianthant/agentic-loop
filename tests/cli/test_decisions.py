import json

from fleet.store import Decision, DecisionsStore
from tests.cli.controls_support import ControlsCase


class DecisionsSettleTest(ControlsCase):
    def test_settle_removes_the_decision_and_prints_its_reason(self):
        store = DecisionsStore(self.accounts.path)
        store.add(Decision("msg_q1", "question", "ctx_gone", "Which base?", "Which base?", 100))
        code, out, error = self.fleet("decisions", "settle", "msg_q1", "--reason", "the ticket landed")
        self.assertEqual((code, error), (0, ""))
        result = json.loads(out)
        self.assertEqual((result["settled"], result["reason"]), ("msg_q1", "the ticket landed"))
        self.assertIn("settled by hand: the ticket landed", result["log"][0])
        self.assertEqual(store.list_decisions(), [])

    def test_an_unknown_decision_is_refused(self):
        code, out, error = self.fleet("decisions", "settle", "msg_none", "--reason", "x")
        self.assertEqual(code, 1)
        self.assertIn("no decision msg_none", error)
        self.assertEqual(out, "")
