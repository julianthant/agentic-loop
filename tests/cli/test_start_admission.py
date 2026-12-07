import unittest
from time import time

from fleet.loop.run.actions import Seat, claim_text, worker_start_key
from fleet.store import LeaseSession, open_project
from fleet.store.accounts import AccountKey, UsageReading, UsageWindow
from fleet.tracking.api import Project, Tracking
from tests.cli import test_controls as controls

REPO, SOL = controls.REPO, controls.SOL


class StartAdmissionTest(unittest.TestCase):
    setUp = controls.ControlsTest.setUp
    orca_at = controls.ControlsTest.orca_at
    read_usage = controls.ControlsTest.read_usage
    fleet = controls.ControlsTest.fleet
    leases = controls.ControlsTest.leases

    def claim(self, issue, account="acct-codex", route=SOL):
        card = next(row for row in self.tracking.rows if row["number"] == issue)["card"]
        card["agent"] = {"text": claim_text(Seat("mac", account, route, "hard", "0123456789ab"))}

    def test_a_manual_start_on_an_unreserved_claim_does_not_fill_a_full_account(self):
        self.assertEqual(self.fleet("start", "7")[0], 0)
        self.claim(8)
        code, _, err = self.fleet("start", "8")
        self.assertNotEqual(code, 0)
        self.assertIn("no free sessions", err)
        self.assertEqual(len(self.orca.workers), 1)
        self.assertEqual([lease.issue for lease in self.leases()], [7])

    def test_a_seat_held_in_another_served_project_counts_against_the_cap(self):
        other = self.root.parent / "other.sqlite3"
        with open_project(other, accounts={"acct-codex": {"agent": "codex"}}) as store:
            store.open_lease(3, "coder", repository="example-org/other", stage="Coding",
                             session=LeaseSession("ctx_other", "term_other", "mac", "acct-codex", SOL, "normal"))
        served = {REPO: Project(self.database)}
        tracking = Tracking(served | {"example-org/other": Project(other)}, None, accounts_database=self.accounts.path)
        tracking.register_projects()
        self.claim(8)
        code, _, err = self.fleet("start", "8")
        self.assertNotEqual(code, 0)
        self.assertIn("no free sessions", err)
        self.assertEqual(self.orca.workers, [])
        Tracking(served, None, accounts_database=self.accounts.path).register_projects()
        self.claim(8)
        self.assertEqual(self.fleet("start", "8")[0], 0)

    def test_an_unissued_claim_dispatches_the_effective_route_and_counts_its_family(self):
        with (self.config / "config.toml").open("a", encoding="utf-8") as config:
            config.write('acct-claude = { sessions = { claude = 1 }, opus_as = "sonnet/medium", '
                         'model_stop = { opus = { session = 0 } } }\n')
        self.accounts.record_pass(
            {AccountKey("mac", "claude", "acct-claude"): UsageReading(time(), (UsageWindow("session", 1, None),))},
            now=time(),
        )
        self.claim(7, "acct-claude", controls.OPUS)
        code, _, err = self.fleet("start", "7")
        self.assertEqual((code, err), (0, ""))
        [worker] = self.orca.workers
        [request] = self.orca.starts
        expected = "claude/sonnet/medium"
        self.assertEqual(worker["model"], "sonnet")
        self.assertEqual(self.accounts.check_state(worker_start_key(request))["result"]["route"], expected)
        self.assertEqual(self.leases()[0].session.route, expected)
        self.claim(8, "acct-claude", controls.OPUS)
        code, _, err = self.fleet("start", "8")
        self.assertNotEqual(code, 0)
        self.assertIn("no free sessions", err)
        self.assertEqual(len(self.orca.workers), 1)


if __name__ == "__main__":
    unittest.main()
