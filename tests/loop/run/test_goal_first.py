from types import SimpleNamespace

from time import time

from fleet.loop.decide import Action
from fleet.loop.run.actions import Seat, claim_text, launch_worker, request_key, retire_claim, seatable
from fleet.orca.adapter import OrcaError, retry_id
from fleet.orca.launch import launch_operation
from fleet.orca.fake import FakeOrca
from fleet.store import LeaseSession, open_project
from fleet.store.accounts import AccountKey

from .support import MACHINE, REPO, ROUTE, LoopCase


class UnknownLaunchOnce(FakeOrca):
    """Reserves the start as the adapter does, then loses Orca's reply once."""

    lost = False

    def start_worker(self, **fields):
        if not self.lost:
            self.lost = True
            self.record("start_worker", **{k: v for k, v in fields.items() if k != "before_start"})
            fields["before_start"]()
            raise OrcaError("agent launch: timed out")
        return super().start_worker(**fields)


class RacingReservation(FakeOrca):
    """Another caller reserves the same request with the other way of starting just before this one does."""

    def __init__(self, accounts, key, winner):
        super().__init__()
        self.accounts, self.key, self.winner = accounts, key, winner

    def start_worker(self, **fields):
        self.accounts.record_check(self.key, self.winner | {"checked_at": time()})
        return super().start_worker(**fields)


class GoalFirstTest(LoopCase):
    def setUp(self):
        super().setUp()
        self.loop.machine = {**MACHINE, "goal_first": ["codex"]}

    def starts(self):
        return [fields for name, fields in self.orcas["mac"].calls if name == "start_worker"]

    def test_a_goal_first_agent_is_launched_with_its_lease_identity_in_the_brief(self):
        self.check()
        [start] = self.starts()
        [lease] = self.leases()
        self.assertTrue(start["goal_first"])
        self.assertTrue(lease.session.dispatch.startswith("launch-"))
        self.assertTrue(start["brief"].startswith("/goal "))
        self.assertIn(f"FLEET_DISPATCH_ID={lease.session.dispatch} FLEET_RUN=run_fleet", start["brief"])
        self.assertNotIn("<your Dispatch ID>", start["brief"])
        with open_project(self.project.database) as store:
            store.update_lease(1, "coder", dispatch=lease.session.dispatch, terminal=lease.session.terminal)

    def test_the_launch_operation_is_saved_before_the_start_and_reused_after_an_unknown_outcome(self):
        self.orcas["mac"] = self.loop.orcas["mac"] = UnknownLaunchOnce()
        self.check()
        self.assertEqual(self.leases(), [])
        self.clock.now += 61
        self.check()
        first, second = self.starts()
        self.assertRegex(first["operation"], r"^\d{13}-[0-9a-f]{32}$")
        self.assertEqual((second["operation"], second["request"]), (first["operation"], first["request"]))
        self.assertEqual(len(self.leases()), 1)

    def test_a_retry_replays_the_saved_launch_whatever_the_config_and_title_now_say(self):
        self.orcas["mac"] = self.loop.orcas["mac"] = UnknownLaunchOnce()
        self.check()
        self.loop.machine = MACHINE
        self.tracking.rows[0]["title"] = "renamed"
        self.clock.now += 61
        self.check()
        first, second = self.starts()
        self.assertTrue(second["goal_first"])
        self.assertEqual((second["brief"], second["operation"]), (first["brief"], first["operation"]))

    def test_a_caller_that_lost_the_reservation_to_the_other_way_of_starting_starts_nothing(self):
        request = f"fleet:{REPO}#1:coder:claim-tok"
        winner = {"run": "run_fleet", "host": "mac", "account": "acct-mac", "route": ROUTE, "tier": "normal",
                  "orca_account": "acct-mac", "operation": launch_operation(request, 1765000000000), "brief": "/goal x"}
        orca = RacingReservation(self.accounts, f"worker_start:{retry_id(request)}", winner)
        with self.assertRaisesRegex(OrcaError, "way of starting"):
            launch_worker(orca, self.accounts, MACHINE, Seat("mac", "acct-mac", ROUTE, "normal"), run="run_fleet",
                          worktree="/w", brief="/goal x", title="t", request=request)
        self.assertEqual(orca.workers, [])

    def test_goal_first_agents_take_seats_only_on_the_loop_host(self):
        machine = {**MACHINE, "goal_first": ["grok"]}
        accounts = [SimpleNamespace(key=AccountKey(host, agent, "a")) for host in ("mac", "pc") for agent in ("grok", "codex")]
        self.assertEqual([(a.key.host, a.key.agent) for a in seatable(accounts, machine)],
                         [("mac", "grok"), ("mac", "codex"), ("pc", "codex")])

    def test_a_dead_launched_coder_restarts_launched_and_its_terminal_is_closed(self):
        session = LeaseSession("launch-old", "term_old", "mac", "acct-mac", ROUTE, "normal")
        with open_project(self.project.database, clock=lambda: self.clock.now - 16 * 60) as store:
            store.open_lease(1, "coder", repository=REPO, stage="Coding", session=session)
        self.check()
        self.assertIn(("stop_worker", {"dispatch": "launch-old", "terminal": "term_old"}), self.orcas["mac"].calls)
        [start] = self.starts()
        self.assertTrue(start["goal_first"] and start["brief"].startswith("/goal "))
        [lease] = self.leases()
        self.assertEqual(lease.restarts, 1)
        self.assertIn(f"FLEET_DISPATCH_ID={lease.session.dispatch} ", start["brief"])

    def test_other_agents_keep_the_supervised_worker_start(self):
        self.loop.machine = MACHINE
        self.check()
        [start] = self.starts()
        self.assertFalse(start["goal_first"])
        self.assertEqual(self.leases()[0].session.dispatch, "ctx_1")


class PairedClaimTest(LoopCase):
    hosts = ("mac", "pc")

    def setUp(self):
        super().setUp()
        self.loop.machine = {**MACHINE, "goal_first": ["codex"]}

    def test_a_claim_on_a_paired_host_with_no_reserved_start_is_claimed_again_on_the_loop_host(self):
        # Claimed while goal_first was off; the start stopped before it reserved an Orca request.
        claim = claim_text(Seat("pc", "acct-pc", ROUTE, "normal", "0123456789ab"))
        self.tracking.rows[0]["card"]["agent"] = {"text": claim}
        self.check()
        self.assertEqual([fields for name, fields in self.orcas["pc"].calls if name == "start_worker"], [])
        [lease] = self.leases()
        self.assertEqual(lease.session.host, "mac")
        self.assertTrue(lease.session.dispatch.startswith("launch-"))

    def test_a_paused_start_of_the_old_claim_that_resumes_after_the_reclaim_starts_nothing(self):
        old = Seat("pc", "acct-pc", ROUTE, "normal", "0123456789ab")
        action = Action("start", 1, "coder", 0, "normal")
        request = request_key(self.project, action, seat=old)
        accounts, project = self.accounts, self.project

        class ReclaimedWhilePaused(FakeOrca):
            def start_worker(self, **fields):
                # The loop reclaims while this start, made before goal_first was on, waits in ensure_worktree.
                assert retire_claim(self, accounts, project, action, old)
                return super().start_worker(**fields)

        orca = ReclaimedWhilePaused()
        with self.assertRaisesRegex(OrcaError, "way of starting"):
            launch_worker(orca, self.accounts, MACHINE, old, run="run_fleet", worktree="/w", brief="/goal x",
                          title="t", request=request)
        self.assertEqual(orca.workers, [])
        with self.assertRaisesRegex(OrcaError, "retired"):
            launch_worker(FakeOrca(), self.accounts, MACHINE, old, run="run_fleet", worktree="/w", brief="/goal x",
                          title="t", request=request)

    def test_every_caller_replacing_a_claim_gets_the_same_successor(self):
        old = Seat("pc", "acct-pc", ROUTE, "normal", "0123456789ab")
        action = Action("start", 1, "coder", 0, "normal")
        first = retire_claim(FakeOrca(), self.accounts, self.project, action, old)
        self.assertRegex(first, r"^[0-9a-f]{12}$")
        self.assertEqual(retire_claim(FakeOrca(), self.accounts, self.project, action, old), first)
        # The loop, deciding next, starts under that same token, so its start and fleet start's share one request.
        self.tracking.rows[0]["card"]["agent"] = {"text": claim_text(old)}
        self.check()
        [start] = [fields for name, fields in self.orcas["mac"].calls if name == "start_worker"]
        self.assertIn(f"claim-{first}", start["request"])
