import unittest

from fleet.loop.run.actions import Seat, claim_text
from fleet.store import LeaseSession, open_project, seats
from tests.cli import test_controls as controls

REPO, SOL = controls.REPO, controls.SOL


class StartAdmissionTest(unittest.TestCase):
    setUp = controls.ControlsTest.setUp
    orca_at = controls.ControlsTest.orca_at
    read_usage = controls.ControlsTest.read_usage
    fleet = controls.ControlsTest.fleet
    leases = controls.ControlsTest.leases

    def claim(self, issue):
        card = next(row for row in self.tracking.rows if row["number"] == issue)["card"]
        card["agent"] = {"text": claim_text(Seat("mac", "acct-codex", SOL, "hard", "0123456789ab"))}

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
        self.accounts.reservations(seats.serve, str(other.absolute()))
        self.claim(8)
        code, _, err = self.fleet("start", "8")
        self.assertNotEqual(code, 0)
        self.assertIn("no free sessions", err)
        self.assertEqual(self.orca.workers, [])


if __name__ == "__main__":
    unittest.main()
