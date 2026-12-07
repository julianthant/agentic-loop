from dataclasses import replace

from fleet.store.accounts import AccountKey, UsageReading

from .support import REPO, row
from .test_landing import LandingTest
from .test_rounds import FAILURE, RoundCase, run


class ParkedRoundsTest(RoundCase):
    def setUp(self):
        super().setUp()
        self.orca = self.orcas["mac"]
        self.original = self.leases()[0].session
        self.orca.worker_state.side_effect = self.parked_worker_state

    def parked_worker_state(self, dispatch, *, terminal=None):
        if dispatch == self.original.dispatch:
            return {"projection": {"liveness": {"verdict": "live"}}, "contextTokens": 10_000}
        return self.worker_state(dispatch, terminal=terminal)

    def mails(self):
        return [fields for verb, fields in self.orca.calls if verb == "send_mail"]

    def closed(self):
        return ("close_terminal", {"terminal": self.original.terminal}) in self.orca.calls

    def test_red_ci_wakes_the_same_session_with_the_failed_job(self):
        self.push()
        self.runs(run())
        for _ in range(4):
            self.check()
        self.assertEqual(self.starts(), [])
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
        self.loop.machine = self.loop.machine | {"limits": {"acct-mac": {"sessions": 0}}}
        self.accounts.record_pass({old: UsageReading(self.clock.now, ()), spare: UsageReading(self.clock.now, ())},
                                  now=self.clock.now)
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


class ParkedLandingTest(LandingTest):
    def test_landing_closes_parked_coder(self):
        self.approve()
        close = ("close_terminal", {"terminal": "term_old_1"})
        self.assertNotIn(close, self.orcas["mac"].calls)
        sha = self.remote_sha()
        self.tracking.rows[0].update(state="closed", pull_request={"number": 16, "state": "MERGED", "head": {
            "ref": self.ticket().branch, "sha": sha, "repo": {"full_name": REPO},
        }})
        self.check()
        self.assertIn(close, self.orcas["mac"].calls)
