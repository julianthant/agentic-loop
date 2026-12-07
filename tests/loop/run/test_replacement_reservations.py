from unittest.mock import patch

from fleet.loop.run.actions import AccountHeld, Seat, launch_worker
from fleet.orca import OrcaError
from fleet.store import StoreError
from tests.loop.run.support import MACHINE, ROUTE, AskerCase


class ReplacementReservationTest(AskerCase):
    def replace(self, request):
        return launch_worker(
            self.orca, self.accounts, MACHINE, Seat("mac", "acct-mac", ROUTE, "normal"), run="run_fleet",
            worktree=str(self.project.root), brief="Continue.", title="coder", request=request,
            occupant=(str(self.project.database), 1, "coder"),
        )

    def assert_incumbent_can_receive_and_be_replaced(self):
        self.relay_late()
        self.assertEqual(self.sent_to(), ["term_new_1"])
        self.assertEqual(self.questions(), {})
        self.assertNotEqual(self.replace("fleet:another-replacement").dispatch, "ctx_new_1")

    def test_a_declined_replacement_releases_question_custody(self):
        self.late()
        with (patch.object(self.accounts, "admit", return_value=(None, "no free sessions")),
              self.assertRaisesRegex(AccountHeld, "no free sessions")):
            self.replace("fleet:declined-handoff")
        self.assertEqual(self.orca.workers, [])
        self.assert_incumbent_can_receive_and_be_replaced()

    def test_two_confirmed_account_mismatches_release_question_custody(self):
        self.late()
        self.orca.ran_on = ["acct-other", "acct-other"]
        with self.assertRaisesRegex(OrcaError, "Both workers were stopped"):
            self.replace("fleet:misrouted-handoff")
        self.assertEqual([worker["state"] for worker in self.orca.workers], ["stopped", "stopped"])
        self.assert_incumbent_can_receive_and_be_replaced()

    def test_an_unknown_start_keeps_the_first_replacement_in_custody(self):
        self.late()
        self.orca.fail_next("start_worker", code="runtime_timeout", request="orca-pending-start")
        with self.assertRaises(OrcaError):
            self.replace("fleet:uncertain-handoff")

        self.relay_late()
        self.assertEqual(self.sent_to(), [])
        with self.assertRaisesRegex(StoreError, "different worker replacement"):
            self.replace("fleet:another-replacement")
        self.assertNotEqual(self.replace("fleet:uncertain-handoff").dispatch, "ctx_new_1")
