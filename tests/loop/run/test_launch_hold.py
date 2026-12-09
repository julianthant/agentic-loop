from fleet.loop.run.custody import LAUNCH_HOLD_SECONDS

from .test_landing import LandingCase
from .test_launch_custody import RecoveredLaunchTest


class LaunchHoldTest(LandingCase):
    queue_conflict = RecoveredLaunchTest.queue_conflict
    lose = RecoveredLaunchTest.lose
    calls = RecoveredLaunchTest.calls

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
