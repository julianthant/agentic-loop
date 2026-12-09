from fleet.orca.adapter import retry_id
from fleet.orca.worker_environment import write_environment

from .test_landing import LandingCase
from .test_launch_custody import RecoveredLaunchTest


class RecoveredBriefTest(LandingCase):
    queue_conflict = RecoveredLaunchTest.queue_conflict
    lose = RecoveredLaunchTest.lose
    store_worker_receipt = RecoveredLaunchTest.store_worker_receipt

    def hold(self, brief):
        self.queue_conflict()

        def plant(request, _operation):
            self.store_worker_receipt(retry_id(request), "ctx_held", "term_held")

        self.lose(plant)
        values = {"FLEET_REPO": self.project.repository, "FLEET_ISSUE": "1", "FLEET_ROLE": "coder",
                  "FLEET_PROJECT": str(self.project.database.parent.parent), "FLEET_DB": str(self.project.database),
                  "FLEET_DISPATCH_ID": "ctx_held"}
        write_environment(self.accounts, "term_held", values)
        if brief is not None:
            self.accounts.record_check("worker_brief:term_held", {"checked_at": self.clock.now, "dispatch": brief[0],
                                                                  "sent": brief[1]})
        self.pr = None
        self.check()
        [lease] = self.leases()
        self.assertEqual(lease.session.terminal, "term_held")
        return [name for name, _ in self.orcas["mac"].calls].count("send_text")

    def test_a_bound_terminal_whose_start_prompt_was_recorded_is_leased_without_another_brief(self):
        self.assertEqual(self.hold(("ctx_held", True)), 0)

    def test_a_bound_terminal_whose_brief_record_says_unsent_is_briefed_once(self):
        self.assertEqual(self.hold(("ctx_held", False)), 1)

    def test_a_normal_start_records_its_start_prompt_as_the_brief(self):
        self.queue_conflict()
        self.check()
        [lease] = self.leases()
        record = self.accounts.check_state(f"worker_brief:{lease.session.terminal}")["result"]
        self.assertEqual((record["dispatch"], record["sent"]), (lease.session.dispatch, True))
