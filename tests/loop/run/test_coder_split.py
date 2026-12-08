import unittest
from datetime import UTC, datetime

from fleet.loop.decide import Action
from fleet.loop.run.seating import PickedSeat, coders
from fleet.store import Lease, LeaseSession
from fleet.store.accounts import AccountKey, UsageReading, UsageWindow

from .support import MACHINE, ROUTE, LoopCase, row
from .test_run import HangingOrca

CLAUDE = "claude/opus/medium"
BALANCED = MACHINE | {"tiers": {"normal": [ROUTE, CLAUDE]},
                      "accounts": {"local_host": "mac", "acct-mac": {"agent": "codex", "hosts": ["mac"]},
                                   "acct-mac-2": {"agent": "codex", "hosts": ["mac"]},
                                   "acct-pc": {"agent": "claude", "hosts": ["pc"]}}}


def held(issue, route, *, dispatch="ctx", started_at=0):
    session = LeaseSession(dispatch, "term", "mac", "acct-mac", route, "normal")
    return Lease(issue, "coder", "owner/repo", "Coding", None, session, 0, started_at, started_at, None, 0)


class CoderSplitTest(LoopCase):
    hosts = ("mac", "pc")

    def setUp(self):
        super().setUp()
        self.loop.machine = BALANCED
        now = self.clock.now
        self.accounts.record_pass({AccountKey("mac", "codex", "acct-mac"): UsageReading(now, ()),
                                   AccountKey("mac", "codex", "acct-mac-2"): UsageReading(now, ()),
                                   AccountKey("pc", "claude", "acct-pc"): UsageReading(now, ())}, now=now)
        self.tracking.rows.append(row(2, status="In Progress"))
        self.open_lease(issue=2, age=60)

    def test_a_down_host_never_wins_the_balance_over_a_reachable_seat(self):
        self.orcas["pc"].down = True
        self.loop.hosts_down.add("pc")
        [start] = [action for action in self.check()["actions"] if action["kind"] == "start"]
        self.assertEqual(start["state"], "started; coders codex 1, claude 0")
        self.assertEqual([lease.session.host for lease in self.leases() if lease.issue == 1], ["mac"])

    def test_a_start_state_shows_the_live_split_without_its_own_pending_launch(self):
        [start] = [action for action in self.check()["actions"] if action["kind"] == "start"]
        self.assertEqual(start["state"], "started; coders codex 1, claude 0")
        self.assertEqual([lease.session.host for lease in self.leases() if lease.issue == 1], ["pc"])

    def test_an_earlier_in_flight_launch_is_not_shown_as_a_live_coder(self):
        orca = self.loop.orcas["pc"] = HangingOrca()
        self.addCleanup(orca.release.set)
        self.loop.check()
        self.tracking.rows.append(row(3, body="Tier: normal\nKind: backend\nBranch: `task/c`"))
        self.clock.now += 1
        [start] = [action for action in self.loop.check()["actions"] if action["kind"] == "start" and action["issue"] == 3]
        self.assertEqual(start["state"], "started; coders codex 1, claude 0")
        orca.release.set()
        self.jobs.wait(5)
        self.assertEqual({lease.issue: lease.session.host for lease in self.leases()}, {1: "pc", 2: "mac", 3: "mac"})

    def test_a_same_check_switch_keeps_its_live_incumbent_in_the_split(self):
        self.orcas["mac"].screens["term_old_2"] = ["You've hit your usage limit."]
        actions = self.check()["actions"]
        self.assertIn("switch", [action["kind"] for action in actions])
        [start] = [action for action in actions if action["kind"] == "start"]
        self.assertEqual(start["state"], "started; coders codex 1, claude 0")

    def fill(self, key):
        self.clock.now += 1
        now = self.clock.now
        readings = {AccountKey("mac", "codex", "acct-mac"): UsageReading(now, ()),
                    AccountKey("mac", "codex", "acct-mac-2"): UsageReading(now, ()),
                    AccountKey("pc", "claude", "acct-pc"): UsageReading(now, ())}
        readings[key] = UsageReading(now, (UsageWindow("weekly", 10, now + 3 * 86400),))
        self.accounts.record_pass(readings, now=now)
        fill_by = datetime.fromtimestamp(now + 5 * 86400, UTC).date().isoformat()
        self.loop.machine = BALANCED | {"limits": {key.account: {"fill_weekly_by": fill_by}}}

    def restart_state(self, key):
        self.clock.now += 16 * 60
        self.tracking.rows = [row(2, status="In Progress")]
        self.fill(key)
        self.check()
        [state] = [action["state"] for action in self.check()["actions"]
                   if action["kind"] == "restart" and action["state"].startswith("started")]
        return state

    def test_a_start_receipt_carries_the_fill_pace_that_chose_its_seat(self):
        self.fill(AccountKey("pc", "claude", "acct-pc"))
        [start] = [action for action in self.check()["actions"] if action["kind"] == "start"]
        self.assertEqual(start["state"], "started; coders codex 1, claude 0; filling claude weekly 10% of 57% pace")

    def test_a_start_receipt_leaves_out_a_pace_when_another_seat_wins(self):
        self.fill(AccountKey("pc", "claude", "acct-pc"))
        self.orcas["pc"].down = True
        self.loop.hosts_down.add("pc")
        [start] = [action for action in self.check()["actions"] if action["kind"] == "start"]
        self.assertEqual(start["state"], "started; coders codex 1, claude 0")

    def test_a_restart_receipt_carries_the_fill_pace_that_chose_its_seat(self):
        state = self.restart_state(AccountKey("mac", "codex", "acct-mac"))
        self.assertRegex(state, r"; filling codex weekly 10% of 57% pace$")

    def test_a_restart_pinned_to_another_host_shows_no_fill_pace(self):
        self.assertNotIn("filling", self.restart_state(AccountKey("pc", "claude", "acct-pc")))


class CoderSplitStateTest(unittest.TestCase):
    def test_the_split_is_left_out_for_one_agent_tiers_and_other_states(self):
        start = Action("start", 1, "coder", 0, "normal")
        seats = [held(2, ROUTE), held(3, CLAUDE, dispatch="pending", started_at=50)]
        self.assertEqual(coders(start, BALANCED, seats, 50, "started"), "; coders codex 1, claude 1")
        weighted = BALANCED | {"split": {"normal": 3, "base": {"claude": 2}}}
        self.assertEqual(coders(start, weighted, seats, 50, "started"), "; coders codex 3, claude 5")
        pace = "claude weekly 10% of 43% pace"
        filled = PickedSeat("pc", "acct-pc", CLAUDE, "normal", fill=pace)
        self.assertEqual(coders(start, BALANCED, seats, 50, "started", filled),
                         f"; coders codex 1, claude 1; filling {pace}")
        self.assertEqual(coders(start, MACHINE, seats, 50, "started", filled), f"; filling {pace}")
        self.assertEqual(coders(start, MACHINE, seats, 50, "started"), "")
        self.assertEqual(coders(start, BALANCED, seats, 50, "waiting: host down"), "")
