from fleet.loop.mail.settle import settle_by_hand
from fleet.loop.run.backstop import SETTLED_WAIT_SECONDS
from fleet.store import DecisionsStore

from .test_rounds import RoundCase

OPERATOR_WAIT = "Waiting on: operator to select the correct base"


class ParkedWaitBackstopTest(RoundCase):
    def setUp(self):
        super().setUp()
        self.decisions = DecisionsStore(self.accounts.path)

    def park(self, reason):
        code, output = self.invoke("--blocked", reason)
        self.assertEqual(code, 0, output)
        self.clock.now = self.ticket().updated_at + 961
        self.check()

    def subjects(self):
        return [decision.subject for decision in self.decisions.list_decisions()]

    def settle(self):
        [decision] = self.decisions.list_decisions()
        self.assertTrue(settle_by_hand(self.decisions, decision.message_id, "parked on purpose", [].append))
        return decision

    def test_a_settled_parked_wait_stays_off_for_the_next_two_checks(self):
        self.park(OPERATOR_WAIT)
        self.assertEqual(self.subjects(), [f"#1 {OPERATOR_WAIT}"])
        self.settle()
        for _ in range(2):
            self.clock.now += 60
            self.check()
            self.assertEqual(self.subjects(), [])

    def test_a_changed_wait_text_republishes_the_item(self):
        self.park(OPERATOR_WAIT)
        self.settle()
        self.check()
        self.assertEqual(self.subjects(), [])
        changed = "Waiting on: operator to approve the new schema"
        self.open_lease(age=0)
        self.park(changed)
        self.assertEqual(self.subjects(), [f"#1 {changed}"])

    def test_a_round_that_moves_republishes_the_item(self):
        self.park(OPERATOR_WAIT)
        settled = self.settle()
        self.check()
        self.assertEqual(self.subjects(), [])
        self.open_lease(age=0)
        self.park(OPERATOR_WAIT)
        [decision] = self.decisions.list_decisions()
        self.assertNotEqual(decision.message_id, settled.message_id)
        self.assertEqual(decision.subject, f"#1 {OPERATOR_WAIT}")

    def test_a_settled_wait_that_outlives_the_stated_age_reappears(self):
        self.park(OPERATOR_WAIT)
        settled = self.settle()
        self.check()
        self.clock.now += SETTLED_WAIT_SECONDS - 1
        self.check()
        self.assertEqual(self.subjects(), [])
        self.clock.now += 2
        self.check()
        self.assertEqual([decision.message_id for decision in self.decisions.list_decisions()], [settled.message_id])

    def test_a_settled_stuck_round_with_no_recorded_wait_keeps_surfacing(self):
        reason = "Waiting for the dependency owner"
        self.park(reason)
        self.settle()
        self.check()
        self.assertEqual(self.subjects(), [f"#1 {reason}"])
