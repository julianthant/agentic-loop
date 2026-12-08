import unittest
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import patch

from fleet.loop.decide import Action
from fleet.loop.run.actions import Seat, claim_text, request_key, worker_start_key
from fleet.loop.run.custody import restart_request_key
from fleet.loop.run.seating import coders, dispatch_seat
from fleet.orca.failure import OrcaError
from fleet.store import LeaseSession, open_project
from fleet.store.accounts import AccountKey, AccountsStoreError, UsageReading, UsageWindow

from .support import MACHINE, REPO, ROUTE, LoopCase, row
from .test_run import HangingOrca

CLAUDE = "claude/opus/medium"
BALANCED = MACHINE | {"tiers": {"normal": [ROUTE, CLAUDE]},
                      "accounts": {"local_host": "mac", "acct-mac": {"agent": "codex", "hosts": ["mac"]},
                                   "acct-mac-2": {"agent": "codex", "hosts": ["mac"]},
                                   "acct-pc": {"agent": "claude", "hosts": ["pc"]}}}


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
        self.assertEqual(start["state"], "started; coders codex 1, claude 1")
        orca.release.set()
        self.jobs.wait(5)
        self.assertEqual({lease.issue: lease.session.host for lease in self.leases()}, {1: "pc", 2: "mac", 3: "mac"})

    def test_a_same_check_switch_keeps_its_live_incumbent_in_the_split(self):
        self.orcas["mac"].screens["term_old_2"] = ["You've hit your usage limit."]
        actions = self.check()["actions"]
        self.assertIn("switch", [action["kind"] for action in actions])
        [start] = [action for action in actions if action["kind"] == "start"]
        self.assertEqual(start["state"], "started; coders codex 2, claude 0")

    def test_a_published_successor_keeps_its_live_incumbent_in_the_split(self):
        self.orcas["mac"].screens["term_old_2"] = ["You've hit your usage limit."]
        submit = self.jobs.submit

        def finish_restart(key, work, **kwargs):
            started = submit(key, work, **kwargs)
            if isinstance(key, tuple) and len(key) > 1 and key[1] == "restart":
                self.jobs.wait(5)
            return started

        with patch.object(self.jobs, "submit", finish_restart):
            actions = self.check()["actions"]
        self.assertIn("switch", [action["kind"] for action in actions])
        [start] = [action for action in actions if action["kind"] == "start"]
        self.assertEqual(start["state"], "started; coders codex 2, claude 0")

    def occupy(self, issue, host, account, route):
        session = LeaseSession(f"ctx_old_{issue}", f"term_old_{issue}", host, account, route, "normal")
        with open_project(self.project.database, clock=lambda: self.clock.now) as store:
            store.open_lease(issue, "coder", repository=REPO, stage="Coding", session=session)
        self.tracking.rows.append(row(issue, status="In Progress"))

    def claim_first_ticket(self):
        claimed = Seat("mac", "acct-mac", ROUTE, "normal", "0123456789ab")
        self.tracking.rows[0]["card"]["agent"] = {"text": claim_text(claimed)}

    def test_a_claim_retired_during_selection_leaves_other_tickets_starting(self):
        self.claim_first_ticket()
        self.tracking.rows.append(row(3, body="Tier: normal\nKind: backend\nBranch: `task/c`"))
        with patch("fleet.loop.run.seating.reserved_claim", return_value=True):
            self.check()
        self.assertEqual(sorted(lease.issue for lease in self.leases()), [1, 2, 3])

    def test_a_claimed_start_reports_the_tier_loads_with_configured_weights(self):
        self.loop.machine = BALANCED | {"split": {"normal": 3}}
        self.claim_first_ticket()
        self.occupy(4, "pc", "acct-pc", CLAUDE)
        [start] = [action for action in self.check()["actions"] if action["kind"] == "start"]
        self.assertEqual(start["state"], "started; coders codex 3, claude 3")

    def test_a_pinned_restart_reports_the_tier_loads_with_configured_weights(self):
        self.loop.machine = BALANCED | {"split": {"normal": 3}}
        self.clock.now += 16 * 60
        self.tracking.rows = [row(2, status="In Progress")]
        self.occupy(4, "pc", "acct-pc", CLAUDE)
        self.occupy(5, "mac", "acct-mac", ROUTE)
        now = self.clock.now
        self.accounts.record_pass({AccountKey("mac", "codex", "acct-mac"): UsageReading(now, ()),
                                   AccountKey("pc", "claude", "acct-pc"): UsageReading(now, ())}, now=now)
        with patch("fleet.store.leases.ProjectStore.reroute_route", return_value=ROUTE):
            self.check()
            [state] = [action["state"] for action in self.check()["actions"]
                       if action["kind"] == "restart" and action["state"].startswith("started")]
        self.assertEqual(state, "started; coders codex 3, claude 3")

    def replayed_receipt(self, action, request, claim=None, lease=None):
        now = self.clock.now
        self.accounts.record_check(worker_start_key(request), {
            "run": "run_fleet", "host": "mac", "account": "acct-mac", "route": ROUTE, "tier": "normal",
            "orca_account": "acct-mac", "checked_at": now})
        info = SimpleNamespace(agent=claim, kind="backend")
        seat = dispatch_seat(self.accounts, BALANCED | {"split": {"normal": 3}}, self.project, action, info, claim,
                             self.accounts.list_accounts(now=now), self.leases(), ["mac"], "mac", now, lease)
        return coders(action, "started", seat)

    def test_a_replayed_claim_without_a_receipt_reports_the_tier_loads(self):
        self.occupy(4, "pc", "acct-pc", CLAUDE)
        self.claim_first_ticket()
        action = Action("start", 1, "coder", 0, "normal")
        receipt = self.replayed_receipt(action, request_key(self.project, action, claim="0123456789ab"),
                                        claim=self.tracking.rows[0]["card"]["agent"]["text"])
        self.assertEqual(receipt, "; coders codex 3, claude 3")

    def test_a_replayed_restart_without_a_receipt_reports_the_tier_loads(self):
        [lease] = self.leases()
        self.occupy(4, "pc", "acct-pc", CLAUDE)
        action = Action("restart", 2, "coder", 1, "normal")
        request = restart_request_key(self.accounts, self.project, action, lease)
        self.assertEqual(self.replayed_receipt(action, request, lease=lease), "; coders codex 3, claude 3")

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

    def test_a_recovered_launch_keeps_the_receipt_of_its_original_pick(self):
        key = AccountKey("pc", "claude", "acct-pc")
        self.fill(key)
        start_worker = self.orcas["pc"].start_worker

        def unanswered(**fields):
            start_worker(**fields)
            raise OrcaError("start_worker failed", "runtime_timeout", "orca-pending-start")

        with patch.object(self.orcas["pc"], "start_worker", unanswered):
            self.check()
        self.clock.now += 120
        self.accounts.record_pass({AccountKey("mac", "codex", "acct-mac"): UsageReading(self.clock.now, ()),
                                   key: UsageReading(self.clock.now, (UsageWindow("weekly", 99, None),))},
                                  now=self.clock.now)
        [start] = [action for action in self.check()["actions"] if action["kind"] == "start"]
        self.assertEqual(start["state"], "started; coders codex 1, claude 0; filling claude weekly 10% of 57% pace")

    def test_a_failed_reservation_write_leaves_other_tickets_starting(self):
        self.tracking.rows.append(row(3, body="Tier: normal\nKind: backend\nBranch: `task/c`"))
        admit = self.accounts.admit

        def locked(request, *args, **fields):
            if "#1:" in fields["base"]:
                raise AccountsStoreError("database is locked")
            return admit(request, *args, **fields)

        with patch.object(self.accounts, "admit", locked):
            self.check()
        self.assertEqual(sorted(lease.issue for lease in self.leases()), [2, 3])

    def test_a_restart_receipt_carries_the_fill_pace_that_chose_its_seat(self):
        state = self.restart_state(AccountKey("mac", "codex", "acct-mac"))
        self.assertRegex(state, r"; filling codex weekly 10% of 57% pace$")

    def test_a_restart_pinned_to_another_host_shows_no_fill_pace(self):
        self.assertNotIn("filling", self.restart_state(AccountKey("pc", "claude", "acct-pc")))


class CoderSplitStateTest(unittest.TestCase):
    def test_a_receipt_shows_only_what_its_pick_used(self):
        start = Action("start", 1, "coder", 0, "normal")
        pace = "claude weekly 10% of 43% pace"
        split = (("codex", 3), ("claude", 5))
        picked = Seat("pc", "acct-pc", CLAUDE, "normal", receipt=(split, pace))
        self.assertEqual(coders(start, "started", picked), f"; coders codex 3, claude 5; filling {pace}")
        one_agent = Seat("pc", "acct-pc", CLAUDE, "normal", receipt=(split[1:], pace))
        self.assertEqual(coders(start, "started", one_agent), f"; coders claude 5; filling {pace}")
        unfilled = Seat("pc", "acct-pc", CLAUDE, "normal", receipt=(split[1:], None))
        self.assertEqual(coders(start, "started", unfilled), "; coders claude 5")
        self.assertEqual(coders(start, "waiting: host down", picked), "")
        self.assertEqual(coders(start, "started", Seat("pc", "acct-pc", CLAUDE, "normal")), "")
