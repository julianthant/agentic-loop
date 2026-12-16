import unittest
from types import SimpleNamespace
from unittest.mock import patch

from fleet.loop.decide import Ticket
from fleet.loop.run import landing

from .support import Clock, REPO


class PushAlertTest(unittest.TestCase):
    def setUp(self):
        self.clock = Clock(10_000)
        self.loop = SimpleNamespace(clock=self.clock, _down=set, orcas={"local": None}, missing_landing_ci={},
                                    jobs=SimpleNamespace(error=lambda key: None))
        self.project = SimpleNamespace(repository=REPO, database="unused", hosts={"local": None})
        self.tickets = {i: Ticket(i, True, None, None, type="Task") for i in range(1, 5)}
        self.states = {i: SimpleNamespace(repository=REPO, issue=i, key=(REPO, i), tier="normal", updated_at=1,
                                          state="push", blocked=None, host="local", head_sha="abc", dispatch="d")
                       for i in self.tickets}
        self.times = {1: 10_000, 2: None, 3: None}
        store = self.enterContext(patch("fleet.loop.run.landing_slot.open_project")).return_value.__enter__.return_value
        self.unheld_since = None
        store.landing_snapshot.side_effect = lambda repo: (self.times.copy(), self.unheld_since)
        store.ticket_round.side_effect = lambda repo, issue: self.states.get(issue)

    def flags(self, *issues):
        return landing.flags(self.loop, self.project, [self.states[i] for i in issues], self.tickets)

    def test_only_waiters_are_exempt_and_the_holder_gets_its_own_interval(self):
        [outside] = self.flags(1, 2, 3, 4)
        self.assertEqual((outside["issue"], outside["reason"]), (4, "push has not advanced for 166 min"))
        self.clock.now += 15 * 60
        [holder] = self.flags(1, 2, 3)
        self.assertEqual((holder["issue"], holder["at"], holder["reason"]),
                         (1, 10_000, "push has not advanced for 15 min"))
        self.states[1].updated_at = self.clock.now
        self.assertEqual(self.flags(1, 2, 3), [])
        self.clock.now += 86400
        self.states[1].state = "landing"
        self.assertEqual(self.flags(1, 2, 3), [])
        self.states[2].host = "gone"
        [error] = self.flags(1, 2, 3)
        self.assertEqual(error["reason"], "the landing worktree host is unavailable")

    def test_one_alert_counts_waiters_when_an_inactive_holder_is_not_released(self):
        for status in ("closed", "blocked", "missing ticket", "missing round", "blocked round"):
            with self.subTest(status=status):
                self.tickets[1] = Ticket(1, status != "closed", None, None, type="Task",
                                         open_blockers=(9,) if status == "blocked" else ())
                if status == "missing ticket":
                    del self.tickets[1]
                if status == "blocked round":
                    self.states[1].blocked = "blocked"
                with patch.dict(self.states):
                    if status == "missing round":
                        del self.states[1]
                    self.clock.now = 10_899
                    self.assertEqual(self.flags(2, 3), [])
                    self.clock.now += 1
                    [alert] = self.flags(2, 3)
                    self.assertEqual((alert["issue"], alert["at"]), (1, 10_000))
                    self.assertIn("#1", alert["reason"])
                    self.assertIn("2 tickets waiting", alert["reason"])

    def test_unheld_queue_alerts_once_at_the_limit_even_without_the_first_ticket(self):
        self.times = {3: None, 2: None, 4: None}
        self.unheld_since = self.clock.now
        del self.tickets[3]
        self.clock.now += 899
        self.assertEqual(self.flags(2, 4), [])
        self.clock.now += 1
        [alert] = self.flags(2, 4)
        self.assertEqual((alert["issue"], alert["at"], alert["condition"]), (3, 10_000, "landing"))
        self.assertIn("#3", alert["reason"])
        self.assertIn("2 tickets waiting", alert["reason"])
        self.clock.now += 60
        self.assertEqual(self.flags(2, 4), [alert])

    def test_old_waiters_get_a_fresh_interval_after_each_release(self):
        self.states[1].state = "landing"
        self.clock.now += 3600
        self.assertEqual(self.flags(1, 2, 3), [])
        del self.times[1]
        self.unheld_since = self.clock.now
        self.assertEqual(self.flags(2, 3), [])
        self.times[2] = self.clock.now
        self.states[2].state = "landing"
        self.clock.now += 3600
        self.assertEqual(self.flags(2, 3), [])
        del self.times[2]
        self.unheld_since = self.clock.now
        self.clock.now += 899
        self.assertEqual(self.flags(3), [])
        self.clock.now += 1
        [alert] = self.flags(3)
        self.assertIn("0 tickets waiting", alert["reason"])

    def test_specific_failure_for_the_first_waiter_stays_visible(self):
        self.times = {2: None, 3: None}
        self.unheld_since = 1
        self.states[2].host = "gone"
        [alert] = self.flags(2, 3)
        self.assertEqual(alert["reason"], "the landing worktree host is unavailable")
