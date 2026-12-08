import unittest

from fleet.orca import Orca, OrcaError
from tests.orca.support import Runner, ok


class SendReceiptTest(unittest.TestCase):
    def test_a_send_without_a_message_names_the_recipient_and_orcas_state(self):
        for receipt, state in (({"recordedOnTask": "task_1", "next": "NOT delivered as mail"}, "NOT delivered as mail"),
                               ({"messageIds": [], "recipients": 0}, '"recipients": 0')):
            with self.subTest(receipt=receipt), self.assertRaises(OrcaError) as raised:
                Orca(Runner(ok(receipt))).send_mail(to="term_coder", kind="status", subject="s", body="b", request="k")
            self.assertIn("term_coder", str(raised.exception))
            self.assertIn(state, str(raised.exception))
