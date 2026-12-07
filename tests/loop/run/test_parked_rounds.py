from dataclasses import replace
from unittest.mock import patch

from fleet.orca import OrcaError
from fleet.store import open_project
from fleet.store.accounts import AccountKey, UsageReading, UsageWindow

from .support import REPO, row
from .test_rounds import FAILURE, RoundCase, run


class ParkedRoundsTest(RoundCase):
    def setUp(self):
        super().setUp()
        self.orca = self.orcas["mac"]
        self.original = self.leases()[0].session
        self.report_context(10_000)
        self.orca.worker_state.side_effect = self.parked_worker_state

    def parked_worker_state(self, dispatch, *, terminal=None):
        if dispatch == self.original.dispatch:
            return {"projection": {"liveness": {"verdict": "live"}}}
        return self.worker_state(dispatch, terminal=terminal)

    def report_context(self, tokens):
        with open_project(self.project.database) as store:
            store.update_lease(1, "coder", dispatch=self.original.dispatch, terminal=self.original.terminal,
                               event={"kind": "prompt", "model": self.original.route.split("/")[1],
                                      "session_id": "provider-session", "context_tokens": tokens})

    def mails(self):
        return [fields for verb, fields in self.orca.calls if verb == "send_mail"]

    def closed(self):
        return ("close_terminal", {"terminal": self.original.terminal}) in self.orca.calls

    def test_red_ci_wakes_the_same_session_with_the_failed_job(self):
        self.push()
        self.runs(run())
        self.clock.now += 30
        reports = [action for _ in range(4) for action in self.check()["actions"] if action["kind"] == "wake"]
        [report] = reports
        self.assertEqual((report["repository"], report["issue"]), (REPO, 1))
        self.assertRegex(report["state"], r"woke after (2[89]|30) seconds parked")
        self.assertEqual(self.starts(), [])
        self.assertEqual(len(self.mails()), 1)
        [mail] = self.mails()
        self.assertEqual(mail["to"], self.original.terminal)
        self.assertIn(FAILURE, mail["body"])
        self.assertEqual([lease.session for lease in self.leases()], [self.original])
        self.assertFalse(self.closed())

    def test_expired_terminal_is_closed_and_the_round_starts_cold(self):
        self.push()
        self.assertFalse(self.closed())
        self.clock.now += 23 * 3600 + 1
        self.accounts.record_pass({AccountKey("mac", "codex", "acct-mac"): UsageReading(self.clock.now, ())},
                                  now=self.clock.now)
        self.runs(run())
        for _ in range(4):
            self.check()
        self.assertTrue(self.closed())
        self.assertEqual(len(self.starts()), 1)
        self.assertEqual(self.mails(), [])

    def test_exhausted_account_closes_parked_terminal_and_starts_cold(self):
        old = AccountKey("mac", "codex", "acct-mac")
        spare = replace(old, account="acct-spare")
        self.clock.now += 1
        exhausted = UsageWindow("session", 100, self.clock.now + 3600)
        self.accounts.record_pass({old: UsageReading(self.clock.now, (exhausted,)),
                                   spare: UsageReading(self.clock.now, ())}, now=self.clock.now)
        self.push()
        self.assertFalse(self.closed())
        self.runs(run())
        for _ in range(4):
            self.check()
        self.assertTrue(self.closed())
        self.assertEqual(len(self.starts()), 1)
        self.assertEqual([lease.session.account for lease in self.leases()], ["acct-spare"])
        self.assertEqual(self.mails(), [])

    def test_parked_session_gets_no_prompts_or_seat(self):
        self.push()
        self.assertEqual(self.leases(), [])
        self.assertFalse(self.closed())
        self.clock.now += 12 * 60
        self.accounts.record_pass({AccountKey("mac", "codex", "acct-mac"): UsageReading(self.clock.now, ())},
                                  now=self.clock.now)
        self.tracking.rows.append(row(2, body="Tier: normal\nKind: backend\nBranch: `task/b`"))
        self.loop.machine = self.loop.machine | {"limits": {"acct-mac": {"sessions": 1}}}
        for _ in range(3):
            self.check()
        self.assertTrue(all(lease.issue == 2 for lease in self.leases()))
        self.assertEqual(len(self.leases()), 1)
        self.assertFalse(any(verb == "send_text" and fields["terminal"] == self.original.terminal
                             for verb, fields in self.orca.calls))
        self.assertEqual(self.mails(), [])
        self.assertFalse(self.closed())


    def test_context_at_handoff_threshold_starts_cold(self):
        self.report_context(350_000)
        self.push()
        self.runs(run())
        for _ in range(4):
            self.check()
        self.assertTrue(self.closed())
        self.assertEqual(len(self.starts()), 1)
        self.assertEqual(self.mails(), [])

    def test_expiry_closes_without_another_round(self):
        self.push()
        self.loop.machine = self.loop.machine | {"park_minutes": {"codex": 1}}
        self.clock.now += 61
        self.check()
        self.assertTrue(self.closed())
        self.assertEqual((self.leases(), self.starts(), self.mails()), ([], [], []))


    def test_lost_mail_receipt_retries_the_same_request(self):
        self.push()
        self.runs(run())
        self.check()
        self.check()
        send = self.orca.send_mail

        def lose_receipt(**arguments):
            send(**arguments)
            raise OrcaError("mail response lost")

        with patch.object(self.orca, "send_mail", side_effect=lose_receipt):
            self.check()
        self.assertEqual(len(self.orca.woken), 1)
        self.clock.now += 61
        for _ in range(2):
            self.check()
        first, retry = self.mails()
        self.assertEqual(first["request"], retry["request"])
        self.assertEqual(len(self.orca.woken), 1)
        self.assertEqual([lease.session for lease in self.leases()], [self.original])
        self.assertEqual(self.starts(), [])
