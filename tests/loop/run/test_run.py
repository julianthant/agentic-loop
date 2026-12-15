import threading
import time
import unittest

from fleet.loop.mail.registration import register
from fleet.loop.decide import decide
from fleet.loop.run import INTERVAL, Loop, Project
from fleet.loop.run.inputs import read_ticket
from fleet.loop.run.jobs import Jobs, retry_delay
from fleet.loop.run.sweeps import check_sweep, run_sweep
from fleet.orca.failure import CODEX_DISCOVERY_TIMEOUT, OrcaError
from fleet.store import DecisionsStore
from fleet.store.accounts import AccountKey, UsageReading, UsageWindow

from .support import MACHINE, REPO, LoopCase, LoopOrca, quiet_pull, row


class CrashAfterStart(LoopOrca):
    crashed = False

    def start_worker(self, **fields):
        started = super().start_worker(**fields)
        if not self.crashed:
            self.crashed = True
            raise RuntimeError("crashed after start")
        return started


class ConfirmedDiscoveryTimeout(LoopOrca):
    def start_worker(self, **fields):
        self.record("start_worker", request=fields["request"])
        error = OrcaError("orchestration worker-start failed (exit 1): codex's turn start was not observed")
        error.refused, error.provider_diagnostic = True, CODEX_DISCOVERY_TIMEOUT
        raise error


class HangingOrca(LoopOrca):
    def __init__(self):
        super().__init__()
        self.release = threading.Event()

    def ensure_worktree(self, **fields):
        self.release.wait(10)
        return super().ensure_worktree(**fields)


class StartTest(LoopCase):
    def test_start_claims_starts_one_titled_worker_and_opens_its_lease(self):
        result = self.check()
        orca = self.orcas["mac"]
        self.assertEqual([action["state"] for action in result["actions"]], ["starting"])
        self.assertEqual([action["state"] for action in self.started()], ["started; coders codex 0"])
        self.assertEqual([fields["issue"] for name, fields in orca.calls if name == "ensure_worktree"], [1])
        self.assertEqual(len(orca.workers), 1)
        self.assertEqual(orca.workers[0]["worktree"], "/checkouts/mac-worktrees/task/a")
        self.assertEqual(orca.titles[orca.workers[0]["terminal"]], "#1 coder · gpt-sol")
        start = next(fields for name, fields in orca.calls if name == "start_worker")
        self.assertTrue(start["brief"].startswith("Implement "))
        self.assertEqual((start["run"], start["account"]), ("run_fleet", "acct-mac"))
        [lease] = self.leases()
        self.assertEqual((lease.issue, lease.role, lease.session.dispatch), (1, "coder", "ctx_1"))
        self.assertTrue(self.tracking.cards[0][2].startswith("claim "))
        self.assertEqual(self.tracking.cards[1], (1, "stage", "Coding"))
        self.assertEqual(self.tracking.cards[-1], (1, "status", "Active"))

    def test_start_stops_a_misrouted_worker_then_reselects_the_leased_account(self):
        orca = self.orcas["mac"]
        orca.ran_on = ["wrong-account"]
        self.check()
        first, second = [fields for name, fields in orca.calls if name == "start_worker"]
        self.assertNotEqual(first["request"], second["request"])
        self.assertTrue(second["reselect"])
        stopped, running = orca.workers
        self.assertEqual(stopped["state"], "stopped")
        [lease] = self.leases()
        self.assertEqual((lease.session.dispatch, lease.session.account), (running["dispatchId"], "acct-mac"))
        record = self.accounts.check_state("account_mismatch:ctx_1")["result"]
        self.assertEqual(record["ran_on"], "wrong-account")

    def test_start_rejects_an_unverified_account_and_stops_after_the_second_refusal(self):
        orca = self.orcas["mac"]
        orca.ran_on = [None, "wrong-account"]
        self.check()
        self.assertEqual([worker["state"] for worker in orca.workers], ["stopped", "stopped"])
        self.assertEqual(self.leases(), [])
        self.assertIsNone(self.tracking.cards[-1][2])

    def test_a_discovery_timeout_holds_the_account_as_unreachable_before_another_attempt(self):
        self.loop.orcas["mac"] = self.orcas["mac"] = ConfirmedDiscoveryTimeout()
        self.check()
        self.assertEqual(self.accounts.list_accounts()[0].reason, "unreachable")
        self.assertEqual(self.leases(), [])
        self.assertIsNone(self.tracking.cards[-1][2])

    def test_paused_check_records_without_starting_restarting_or_prompting(self):
        self.open_lease(issue=2, age=11 * 60)
        self.open_lease(issue=3, age=16 * 60)
        self.tracking.rows = [row(1), row(2, status="In Progress"), row(3, status="In Progress")]
        orca = self.orcas["mac"]
        orca.titles["operator-pane"] = "Operator session"
        register(self.accounts, "operator-pane")
        orca.inbox = [
            {"id": "q", "type": "question", "subject": "Canary", "body": "Continue?"},
            {"id": "f", "type": "worker_done", "subject": "Canary", "body": "Stopped",
             "payload": {"outcome": "failed"}},
        ]
        self.loop.paused = True
        result = self.check()
        self.assertEqual(result["actions"], [])
        self.assertTrue(result["paused"])
        self.assertEqual(self.accounts.check_state("loop")["result"], result)
        self.assertEqual(orca.workers, [])
        self.assertFalse(any(name == "send_text" for name, _ in orca.calls))
        self.assertEqual({(fields["to"], fields["body"]) for name, fields in orca.calls if name == "send_mail"},
                         {("operator-pane", "Continue?"), ("operator-pane", "Stopped")})
        decisions = DecisionsStore(self.accounts.path).list_decisions()
        self.assertEqual({(entry.message_id, entry.kind) for entry in decisions},
                         {("q", "question"), ("f", "failed report")})

    def test_a_crash_between_claim_and_start_leaves_one_worker_after_a_rerun(self):
        self.orcas["mac"].fail_next("ensure_worktree")
        self.check()
        self.assertEqual((self.orcas["mac"].workers, self.leases()), ([], []))
        self.assertIn((1, "stage", "Coding"), self.tracking.cards)
        self.clock.now += 61
        self.check()
        self.assertEqual(len(self.orcas["mac"].workers), 1)
        self.assertEqual(len(self.leases()), 1)

    def test_a_crash_between_start_and_lease_leaves_one_worker_after_a_rerun(self):
        self.orcas["mac"] = orca = CrashAfterStart()
        self.loop.orcas["mac"] = orca
        self.check()
        self.assertEqual((len(orca.workers), self.leases()), (1, []))
        self.assertEqual([action["state"] for action in self.check()["actions"]],
                         ["failed: RuntimeError: crashed after start", "waiting"])
        self.clock.now += 61
        self.check()
        self.assertEqual(len(orca.workers), 1)
        self.assertEqual([lease.session.dispatch for lease in self.leases()], ["ctx_1"])

    def test_a_hanging_job_does_not_delay_the_next_check(self):
        orca = self.loop.orcas["mac"] = HangingOrca()
        self.addCleanup(orca.release.set)
        began = time.monotonic()
        self.loop.check()
        second = self.loop.check()
        self.assertLess(time.monotonic() - began, 2)
        self.assertEqual(second["actions"][0]["state"], "running")
        orca.release.set()
        self.jobs.wait(5)
        self.assertEqual(len(orca.workers), 1)

    def test_no_free_route_waits(self):
        self.tracking.rows = [row(body="Tier: top")]
        result = self.check()
        self.assertTrue(result["actions"][0]["state"].startswith("waiting: "))
        self.assertEqual(self.orcas["mac"].workers, [])

    def test_a_top_tier_ticket_never_starts_a_coder(self):
        self.loop.machine = MACHINE | {"tiers": {**MACHINE["tiers"], "top": ["claude/opus/medium"]}}
        self.tracking.rows = [row(body="Tier: top")]
        [action] = self.check()["actions"]
        self.assertEqual(action["state"], "waiting: the top tier only advises: no coder starts on it")
        self.assertEqual((self.orcas["mac"].workers, self.tracking.cards), ([], []))

    def test_an_unknown_tier_waits_and_names_the_tiers(self):
        self.tracking.rows = [row(body="Tier: operator live run")]
        [action] = self.check()["actions"]
        self.assertEqual(action["state"], "waiting: unknown tier 'operator live run'; the tiers are normal, hard")
        self.assertEqual((self.orcas["mac"].workers, self.tracking.cards), ([], []))

    def test_one_free_seat_goes_to_one_ticket(self):
        self.loop.machine = MACHINE | {"limits": {"acct-mac": {"sessions": 1}}}
        self.tracking.rows = [row(1), row(2, body="Branch: task/b")]
        states = [action["state"] for action in self.check()["actions"]]
        self.assertEqual(states[0], "starting")
        self.assertTrue(states[1].startswith("waiting: "))


class LeaseTest(LoopCase):
    def test_an_old_lease_gets_one_prompt(self):
        self.open_lease(age=11 * 60)
        self.check()
        self.assertEqual([name for name, _ in self.orcas["mac"].calls if name == "send_text"], ["send_text"])
        self.assertIsNotNone(self.leases()[0].prompted_at)
        self.check()
        self.assertEqual(len([name for name, _ in self.orcas["mac"].calls if name == "send_text"]), 1)

    def test_a_prompt_is_not_dropped_behind_a_start_at_the_same_attempt(self):
        orca = self.loop.orcas["mac"] = HangingOrca()
        self.addCleanup(orca.release.set)
        self.loop.check()
        self.open_lease(age=11 * 60)
        prompts = [action["state"] for action in self.loop.check()["actions"] if action["kind"] == "prompt"]
        self.assertEqual(prompts, ["started"])
        deadline = time.monotonic() + 5
        while self.leases()[0].prompted_at is None and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertIsNotNone(self.leases()[0].prompted_at)

    def test_a_dead_coder_restarts_in_its_worktree_and_a_usage_limit_holds_its_account(self):
        self.accounts.record_pass({AccountKey("mac", "codex", name): UsageReading(self.clock.now - 30, ())
                                   for name in ("acct-mac", "acct-mac-2")}, now=time.time())
        self.open_lease(age=16 * 60)
        self.orcas["mac"].screens["term_old_1"] = ["You've hit your usage limit."]
        self.check()
        orca = self.orcas["mac"]
        self.assertEqual(orca.workers, [])
        self.assertEqual([account.reason for account in self.accounts.list_accounts()], ["quota hold", None])
        hold = self.accounts.list_accounts()[0].quota_until
        self.clock.now += 61
        self.check()
        self.assertEqual(self.accounts.list_accounts()[0].quota_until, hold)
        self.assertIn(("stop_worker", {"dispatch": "ctx_old_1", "terminal": "term_old_1"}), orca.calls)
        [lease] = self.leases()
        self.assertEqual((lease.restarts, lease.session.dispatch), (1, "ctx_1"))
        self.assertLess(lease.age_seconds, 60)
        brief = next(fields["brief"] for name, fields in orca.calls if name == "start_worker")
        self.assertIn("continue from its next step", brief)
        self.assertEqual(lease.session.account, "acct-mac-2")
        self.assertEqual((orca.workers[0]["run"], orca.workers[0]["account"]), ("run_fleet", "acct-mac-2"))
        self.check()
        self.assertEqual(len(orca.workers), 1)


class HostTest(LoopCase):
    hosts = ("mac", "pc")

    def test_a_down_host_is_skipped_and_recorded_once(self):
        self.orcas["pc"].down = True
        self.open_lease(host="pc", age=11 * 60)
        first = self.check()
        self.clock.now += 61
        second = self.check()
        self.assertEqual((first["hosts_down"], second["hosts_down"]), (["pc"], ["pc"]))
        self.assertEqual(second["actions"][0]["state"], "skipped: host down")
        self.assertEqual([log for log in self.logs if "pc" in log], ["fleet loop: host pc does not answer; skipping it"])
        self.orcas["pc"].down = False
        self.clock.now += 121
        self.check()
        self.assertEqual(self.check()["hosts_down"], [])

    def test_tickets_can_use_a_remote_account_with_more_usage_left(self):
        self.tracking.rows = [row(2)]
        self.accounts.record_pass({
            AccountKey("mac", "codex", "acct-mac"): UsageReading(time.time(), (UsageWindow("5h", 50, None),)),
            AccountKey("pc", "codex", "acct-pc"): UsageReading(time.time(), ()),
        }, now=time.time())
        self.check()
        self.assertEqual((self.orcas["mac"].workers, len(self.orcas["pc"].workers)), ([], 1))


class ForceCheckTest(LoopCase):
    def test_a_force_check_runs_before_the_interval(self):
        loop = Loop([self.project], self.tracking, self.orcas, self.accounts, MACHINE, run="run_fleet", log=self.logs.append,
                    read_usage=self.read_usage, pull=quiet_pull)
        stop = threading.Event()
        runner = threading.Thread(target=loop.run, args=(stop,), kwargs={"poll": 0.01})
        runner.start()
        self.addCleanup(loop.jobs.wait, 5)
        self.addCleanup(runner.join)
        self.addCleanup(stop.set)
        deadline = time.monotonic() + 5
        while self.accounts.check_state("loop")["result"] is None and time.monotonic() < deadline:
            time.sleep(0.01)
        first = self.accounts.check_state("loop")["result"]
        request = self.accounts.request_check("loop")["request_id"]
        while self.accounts.check_state("loop")["pending"] and time.monotonic() < deadline:
            time.sleep(0.01)
        state = self.accounts.check_state("loop")
        self.assertFalse(state["pending"])
        self.assertEqual(state["result"]["request_id"], request)
        self.assertLess(state["result"]["checked_at"], first["checked_at"] + INTERVAL)


class PartsTest(unittest.TestCase):
    def test_retries_after_1_2_4_8_then_every_15_minutes(self):
        self.assertEqual([retry_delay(n) for n in range(1, 8)], [60, 120, 240, 480, 900, 900, 900])

    def test_a_failed_job_waits_then_runs_again(self):
        now = [0]
        jobs = Jobs(clock=lambda: now[0])
        jobs.submit("k", lambda: 1 / 0)
        jobs.wait(5)
        self.assertEqual((jobs.state("k"), jobs.submit("k", lambda: None)), ("waiting", False))
        now[0] = 60
        self.assertTrue(jobs.submit("k", lambda: None))

    def test_issue_rows_become_tickets(self):
        body = "Tier: hard\nKind: ui\nBranch: `task/x`"
        ticket, info = read_ticket(row(7, status="Todo", body=body) | {
            "blocked_by": [{"number": 3, "state": "OPEN"}, {"number": 4, "state": "CLOSED"}],
            "pull_request": {"head": {"sha": "abc"}}})
        self.assertEqual((ticket.tier, ticket.open_blockers, ticket.head, ticket.card), ("hard", (3,), "abc", "Todo"))
        self.assertEqual((info.kind, info.branch), ("ui", "task/x"))
        self.assertEqual(ticket.type, "Task")
        untyped, info = read_ticket({"number": 2, "state": "open", "type": None})
        self.assertEqual((untyped.type, info.branch), (None, "task/2"))

    def test_the_branch_line_gives_the_branch_and_drops_the_rest(self):
        for line, branch in (("Branch: `task/x`. PR into main.", "task/x"), ("Branch: task/x", "task/x"),
                             ("Branch: `task/loop/a-b`", "task/loop/a-b"), ("branch:  task/x PR into main", "task/x"),
                             ("Branch: task/x. PR into main.", "task/x")):
            with self.subTest(line=line):
                self.assertEqual(read_ticket(row(body=f"Tier: normal\n{line}\nKind: backend"))[1].branch, branch)

    def test_a_named_blocker_missing_from_the_polled_links_holds_the_start(self):
        body = "Tier: normal\nKind: backend\nBranch: `task/a`\nBlocked by: #3, `other/plans#4`"
        stale = row(1, body=body) | {"blocked_by": [{"number": 3, "state": "CLOSED"}]}
        linked = row(2, body=body) | {"blocked_by": [
            {"number": 3, "state": "CLOSED"},
            {"number": 4, "state": "CLOSED", "repository": {"nameWithOwner": "other/plans"}}]}
        elsewhere = row(3, body=body) | {"blocked_by": [
            {"number": 3, "state": "CLOSED"},
            {"number": 4, "state": "CLOSED", "repository": {"nameWithOwner": "team/project"}}]}
        tickets = [read_ticket(item)[0] for item in (stale, linked, elsewhere)]
        self.assertEqual([ticket.open_blockers for ticket in tickets], [(4,), (), (4,)])
        self.assertEqual([action.issue for action in decide(tickets, [], 0)], [2])

    def test_a_ticket_blocked_by_none_starts(self):
        none = row(1, body="Tier: normal\nKind: backend\nBranch: `task/a`\nBlocked by: none")
        bare = row(2)
        tickets = [read_ticket(item)[0] for item in (none, bare)]
        self.assertEqual([action.issue for action in decide(tickets, [], 0)], [1, 2])

    def test_held_tickets_do_not_start(self):
        later = row(1) | {"labels": [{"name": "later"}]}
        asked = row(2)
        asked["card"]["stage"] = {"name": "Needs you"}
        self.assertEqual(read_ticket(later)[0].labels, frozenset({"later"}))
        self.assertEqual(read_ticket(asked)[0].agent_state, "Needs you")
        tickets = [read_ticket(item)[0] for item in (later, asked, row(3))]
        self.assertEqual([action.issue for action in decide(tickets, [], 0)], [3])


if __name__ == "__main__":
    unittest.main()


class SweepTest(LoopCase):
    def test_a_check_reports_strays_and_deletes_old_closed_evidence(self):
        project = Project(REPO, self.dir, self.project.database, "main", {"mac": "/checkouts/mac"}, ".work")
        self.loop.projects = [project]
        for name in (".work/evidence/f/l/a.png", ".work/stray.txt"):
            (self.dir / name).parent.mkdir(parents=True, exist_ok=True)
            (self.dir / name).write_text("x")
        self.tracking.lookup_rows = [
            {**row(2), "title": "f / l: x", "state": "closed", "closed_at": "2020-01-01T00:00:00Z"},
        ]
        self.check()
        record = next(r for r in self.check()["actions"] if r["kind"] == "sweep")
        self.assertEqual((record["removed"], record["strays"]), ([".work/evidence/f/l"], [".work/stray.txt"]))
        self.assertFalse((self.dir / ".work/evidence/f/l").exists())
        self.assertEqual(next(r for r in self.check()["actions"] if r["kind"] == "sweep")["removed"], [])
        self.assertTrue((self.dir / ".work/stray.txt").exists())

    def test_a_removal_is_reported_even_when_a_later_scan_finishes_before_the_check_reads(self):
        project = Project(REPO, self.dir, self.project.database, "main", {"mac": "/checkouts/mac"}, ".work")
        (self.dir / ".work/evidence/f/l").mkdir(parents=True)
        self.tracking.lookup_rows = [
            {**row(2), "title": "f / l: x", "state": "closed", "closed_at": "2020-01-01T00:00:00Z"},
        ]
        for _ in range(2):
            run_sweep(project, self.tracking, self.loop._sweeps, self.loop._results_lock, 1_800_000_000)
        record = check_sweep(project, self.tracking, self.loop._submit, self.loop._sweeps,
                             self.loop._results_lock, 1_800_000_000)
        self.assertEqual(record["removed"], [".work/evidence/f/l"])
