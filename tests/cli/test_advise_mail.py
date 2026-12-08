from unittest.mock import patch

from fleet.orca import OrcaError
from tests.cli.test_advise import AdviseCase


class AdvisorMailTest(AdviseCase):
    def test_fenced_follow_up_uses_the_replacement_lease(self):
        self.assertEqual(self.ask("first")[0], 0)
        advisor = self.tracking.lease("advisor")
        send = self.orca.send_mail

        def restart_during_send(**message):
            if message["to"] == "pane-reviewer1":
                advisor["session"] |= {"dispatch": "ctx_replacement", "terminal": "term_replacement"}
                raise OrcaError("consumer fenced", code="consumer_fenced")
            return send(**message)

        with patch.object(self.orca, "send_mail", side_effect=restart_during_send) as attempts:
            code, output = self.ask("second")

        self.assertEqual(code, 0, output)
        first, second = [attempt.kwargs for attempt in attempts.call_args_list]
        self.assertEqual((first["to"], second["to"]), ("pane-reviewer1", "term_replacement"))
        self.assertIn("ctx_replacement", second["request"])
        self.assertNotEqual(first["request"], second["request"])
        self.assertEqual(first["body"], second["body"])

    def test_fenced_follow_up_names_the_dispatch_when_the_lease_cannot_be_used(self):
        for remove in (False, True):
            with self.subTest(remove=remove):
                if self.tracking.lease("advisor") is None:
                    self.assertEqual(self.ask("first")[0], 0)

                def fence(**_):
                    if remove:
                        self.tracking.leases.remove(self.tracking.lease("advisor"))
                    raise OrcaError("consumer fenced", code="consumer_fenced")

                with patch.object(self.orca, "send_mail", side_effect=fence) as attempts:
                    code, output = self.ask("second")

                stale = self.orca.starts[-1]["dispatch"]
                self.assertEqual(code, 1, output)
                self.assertIn(stale, output)
                attempts.assert_called_once()
