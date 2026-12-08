from dataclasses import replace

from fleet.store import open_project
from tests.loop.run.support import AskerCase


class LateAnswerReceiptTest(AskerCase):
    def reserve_before_restart(self):
        self.late()
        first, _ = self.leases()
        with open_project(self.project.database) as store:
            _, terminal, _, request, subject, body = store.take_late("msg_1")
            store.restart_session(first, replace(first.session, dispatch="ctx_latest", terminal="term_latest"))
        return {"to": terminal, "kind": "handoff", "request": request, "subject": subject, "body": body}

    def test_an_unsent_reservation_uses_the_current_lease(self):
        previous = self.reserve_before_restart()
        self.relay_late()
        [sent] = self.calls("send_mail")
        self.assertEqual(sent["to"], "term_latest")
        self.assertIn("ctx_latest", sent["request"])
        self.assertNotEqual(sent["request"], previous["request"])
        self.assertEqual(self.questions(), {})

    def test_a_delivered_reservation_is_settled_without_sending_to_the_new_lease(self):
        self.orca.send_mail(**self.reserve_before_restart())
        self.relay_late()
        self.assertEqual(self.sent_to(), ["term_new_1"])
        self.assertEqual(self.questions(), {})
