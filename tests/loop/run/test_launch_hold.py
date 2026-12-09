from fleet.loop.run.custody import LAUNCH_HOLD_SECONDS
from fleet.store import DecisionsStore

from .test_landing import LandingCase
from . import test_launch_custody


class LaunchHoldTest(LandingCase):
    queue_conflict = test_launch_custody.RecoveredLaunchTest.queue_conflict
    lose = test_launch_custody.RecoveredLaunchTest.lose
    calls = test_launch_custody.RecoveredLaunchTest.calls

    def hold(self):
        self.queue_conflict()
        self.loop.machine = {**self.loop.machine, "goal_first": ["codex"]}
        self.lose(lambda _request, _operation: None)
        self.check()
        self.clock.now += LAUNCH_HOLD_SECONDS
        self.check()
        self.assertEqual(len(self.loop.launch_holds), 1)

    def subjects(self):
        return [item.subject for item in DecisionsStore(self.accounts.path).list_decisions()]

    def test_the_launch_hold_reaches_the_operator_and_clears_when_the_ticket_closes(self):
        self.hold()
        self.check()
        self.assertEqual(len(self.subjects()), 1)
        self.tracking.rows[0].update(state="closed")
        self.check()
        self.assertEqual((self.loop.launch_holds, self.subjects()), ({}, []))

    def test_an_unresolved_goal_first_launch_escalates_after_a_bounded_wait(self):
        self.queue_conflict()
        self.loop.machine = {**self.loop.machine, "goal_first": ["codex"]}
        self.lose(lambda _request, _operation: None)
        self.check()
        self.assertEqual(self.loop.launch_holds, {})
        self.clock.now += LAUNCH_HOLD_SECONDS
        self.check()
        (flag,) = self.loop.launch_holds.values()
        self.assertEqual((flag["condition"], flag["issue"]), ("launch-hold", self.ticket().issue))
        self.assertEqual(self.calls("agent", "launch"), [])
        self.assertEqual((self.coders(), self.leases()), ([], []))
