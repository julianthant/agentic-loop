import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import patch

from fleet.loop.run import actions
from fleet.loop.run.custody import note_worker_refusal, recover_idle_replacement, replacement_lock
from fleet.orca.adapter import Orca, OrcaError, retry_id
from fleet.store import open_project
from fleet.store.accounts import AccountKey, AccountsStore, UsageReading, UsageWindow
from fleet.tracking.api import Tracking

from .support import MACHINE, REPO, ROUTE, LoopCase, row


class SwitchCase(LoopCase):
    def setUp(self):
        super().setUp()
        self.tracking.rows = [row(1, status="In Progress")]
        self.open_lease(age=60)
        self.orca = self.orcas["mac"]
        self.usage({"acct-mac": 100, "acct-mac-2": 0})

    def usage(self, rates):
        now = self.clock.now
        self.accounts.record_pass({
            AccountKey("pc" if name == "acct-pc" else "mac", "codex", name): UsageReading(now, (UsageWindow("session", rate, now + 3600),))
            for name, rate in rates.items()
        }, now=now)

    def assert_uncertain(self, host, reason, request="fleet:prior-handoff"):
        api = Tracking({}, None, accounts_database=self.accounts.path)
        [hold] = api.read("loop", None, None)["result"]["uncertain_replacements"]
        self.assertEqual((hold["repository"], hold["issue"], hold["request"], hold["host"]),
                         (REPO, 1, request, host))
        self.assertIn(reason, hold["reason"])

    def pending_replacement(self, state, *, host="mac", machine=MACHINE):
        account = "acct-pc" if host == "pc" else "acct-mac-2"
        session = actions.launch_worker(
            self.orcas[host], self.accounts, machine, actions.Seat(host, account, ROUTE, "normal"),
            run="run_fleet", worktree=str(self.dir), brief="Continue.", title="coder",
            request="fleet:prior-handoff", occupant=(str(self.project.database), 1, "coder"))
        self.orcas[host].harness[session.dispatch] = {"worker": {"state": state}}
        return session

    def lost_replacement_reply(self, state, host="mac"):
        orca = self.orcas[host]
        start = orca.start_worker

        def lose_reply(**fields):
            worker = start(**fields)
            orca.request_receipts[None, retry_id(fields["request"])] = {
                "state": "completed", "method": "orchestration.workerStart",
                "receipt": {"dispatchId": worker["dispatch"], "state": "ready", "effects": [
                    {"kind": "terminal", "role": "agent", "id": worker["terminal"]}]}}
            orca.harness[worker["dispatch"]] = {"worker": {"state": state}}
            raise OrcaError("lost launch reply")

        with patch.object(orca, "start_worker", lose_reply), self.assertRaisesRegex(OrcaError, "lost launch reply"):
            self.pending_replacement(state, host=host)


class RemoteReplacementTest(SwitchCase):
    hosts = ("mac", "pc")

    def setUp(self):
        super().setUp()
        self.usage({"acct-mac": 100, "acct-mac-2": 0, "acct-pc": 0})

    def test_a_stopped_remote_replacement_releases_custody_after_a_lost_reply(self):
        self.lost_replacement_reply("stopped", "pc")
        self.check()
        self.assertEqual(self.leases()[0].session.account, "acct-mac-2")

    def test_a_missing_remote_receipt_reports_the_destination_without_starting_or_stopping(self):
        self.lost_replacement_reply("ready", "pc")
        remote = self.orcas["pc"]
        remote.request_receipts.clear()
        self.check()
        self.assert_uncertain("pc", "dispatch")
        self.assertEqual(self.orca.workers, [])
        self.assertEqual([worker["state"] for worker in remote.workers], ["ready"])
        self.assertEqual(self.leases()[0].session.dispatch, "ctx_old_1")

    def test_a_live_remote_replacement_keeps_custody_after_a_lost_reply(self):
        self.lost_replacement_reply("ready", "pc")
        self.check()
        self.assertEqual(self.leases()[0].session.dispatch, "ctx_old_1")
        self.assertEqual(self.orca.workers, [])
        self.assertIn(("worker_state", {"dispatch": "ctx_1"}), self.orcas["pc"].calls)


class SwitchJobsTest(SwitchCase):
    def test_a_different_switch_takes_an_idle_hold_without_a_start_record(self):
        with open_project(self.project.database) as store:
            store.reserve_replacement(1, "coder", "fleet:prior-handoff")
        self.orca.harness["ctx_old_1"] = {"worker": {"state": "stopped"}}
        self.check()
        self.assertEqual(len(self.orca.workers), 1)
        self.assertNotEqual(self.leases()[0].session.dispatch, "ctx_old_1")
        with open_project(self.project.database) as store:
            self.assertIsNone(store.replacement_request("ctx_old_1"))

    def uncertain_goal_first(self, *, accepted):
        start = self.orca.start_worker

        def interrupt(**fields):
            if accepted:
                start(**fields)
            else:
                fields["before_start"]()
            raise OrcaError("launch interrupted")

        with patch.object(self.orca, "start_worker", interrupt), self.assertRaisesRegex(OrcaError, "launch interrupted"):
            self.pending_replacement("ready", machine=MACHINE | {"goal_first": ["codex"]})
        with (patch.object(self.orca, "start_worker", wraps=start) as launch,
              patch.object(self.orca, "close_terminal", wraps=self.orca.close_terminal) as close,
              patch.object(self.orca, "stop_worker", wraps=self.orca.stop_worker) as stop):
            self.check()
            launch.assert_not_called()
            close.assert_not_called()
            stop.assert_not_called()
        self.assertEqual(len(self.orca.workers), int(accepted))
        self.assertEqual(self.leases()[0].session.dispatch, "ctx_old_1")
        self.assert_uncertain("mac", "goal-first")
        with open_project(self.project.database) as store:
            self.assertEqual(store.replacement_request("ctx_old_1"), "fleet:prior-handoff")
            store.cancel_replacement("fleet:prior-handoff")
        self.clock.now += 60
        self.loop.paused = True
        self.assertEqual(self.check()["uncertain_replacements"], [])

    def test_a_saved_operation_before_launch_never_starts_a_worker_in_recovery(self):
        self.uncertain_goal_first(accepted=False)

    def test_a_lost_goal_first_reply_is_visible_without_replaying_or_closing_the_worker(self):
        self.uncertain_goal_first(accepted=True)

    def recorded_goal_first(self, rows, hosts=("local",)):
        start, call = self.orca.start_worker, self.orca.call

        def launch(**fields):
            return start(**fields) | {"pane": "pane-1", "execution_host": "local"}

        def listing(argv, timeout):
            self.assertEqual(argv[1:3], ["terminal", "list"])
            self.assertIn(f"path:{self.dir}", argv)
            result = {"hostScope": {"hostIds": hosts}, "terminals": rows}
            return 0, json.dumps({"ok": True, "result": result})

        def inspect(*args, **kwargs):
            if args[0] in ("terminal", "agent"):
                return Orca(listing).call(*args, **kwargs)
            return call(*args, **kwargs)

        with patch.object(self.orca, "start_worker", launch):
            self.pending_replacement("ready", machine=MACHINE | {"goal_first": ["codex"]})
        with patch.object(self.orca, "call", inspect):
            self.check()

    def test_a_recorded_goal_first_replacement_releases_custody_after_pane_exit(self):
        self.recorded_goal_first([])
        self.assertEqual(self.leases()[0].session.account, "acct-mac-2")

    def test_a_connected_goal_first_terminal_keeps_custody(self):
        self.recorded_goal_first([{"handle": "term_1"}])
        self.assertEqual(self.leases()[0].session.dispatch, "ctx_old_1")
        self.assertEqual(len(self.orca.workers), 1)

    def test_a_surviving_goal_first_pane_keeps_custody(self):
        self.recorded_goal_first([{"handle": "moved", "recordedPaneKey": "pane-1"}])
        self.assertEqual(self.leases()[0].session.dispatch, "ctx_old_1")
        self.assertEqual(len(self.orca.workers), 1)

    def test_an_uncovered_goal_first_host_keeps_custody(self):
        self.recorded_goal_first([], hosts=("other",))
        self.assertEqual(self.leases()[0].session.dispatch, "ctx_old_1")

    def test_a_switch_takes_custody_after_the_prior_replacement_stopped(self):
        prior = self.pending_replacement("stopped")
        self.check()
        [lease] = self.leases()
        self.assertEqual((lease.session.account, lease.restarts), ("acct-mac-2", 1))
        self.assertNotEqual(lease.session.dispatch, prior.dispatch)
        with open_project(self.project.database) as store:
            self.assertIsNone(store.replacement_request("ctx_old_1"))

    def test_a_switch_refuses_while_the_prior_replacement_is_live(self):
        self.pending_replacement("ready")
        self.check()
        states = [record["state"] for record in self.check()["actions"] if record["kind"] == "switch"]
        self.assertIn("failed: StoreError: a different worker replacement still holds question custody", states)
        self.assertEqual(self.leases()[0].session.dispatch, "ctx_old_1")
        self.assertEqual(len(self.orca.workers), 1)
        with open_project(self.project.database) as store:
            self.assertEqual(store.replacement_request("ctx_old_1"), "fleet:prior-handoff")

    def test_a_switch_recovers_a_stopped_replacement_from_its_receipt(self):
        self.lost_replacement_reply("stopped")
        self.check()
        [lease] = self.leases()
        self.assertEqual((lease.session.account, lease.restarts), ("acct-mac-2", 1))
        self.assertNotEqual(lease.session.dispatch, self.orca.workers[0]["dispatchId"])

    def test_a_lost_reply_does_not_release_a_live_replacement(self):
        self.lost_replacement_reply("ready")
        self.check()
        self.assertEqual(self.leases()[0].session.dispatch, "ctx_old_1")
        self.assertEqual(len(self.orca.workers), 1)
        with open_project(self.project.database) as store:
            self.assertEqual(store.replacement_request("ctx_old_1"), "fleet:prior-handoff")

    def test_restart_finishes_retirement_while_the_predecessor_is_live(self):
        prior = self.pending_replacement("stopped")
        self.orca.harness["ctx_old_1"] = {"worker": {"state": "ready"}}
        request = "fleet:prior-handoff"
        self.assertTrue(note_worker_refusal(self.accounts, request, request, dispatch=prior.dispatch))
        recover_idle_replacement(self.orca, AccountsStore(self.accounts.path), self.project.database, self.leases()[0])
        with open_project(self.project.database) as store:
            self.assertIsNone(store.replacement_request("ctx_old_1"))
        self.check()
        self.assertEqual(self.leases()[0].session.account, "acct-mac-2")

    def test_retirement_does_not_release_a_newer_live_attempt(self):
        prior = self.pending_replacement("stopped")
        request = "fleet:prior-handoff"
        self.assertTrue(note_worker_refusal(self.accounts, request, request, dispatch=prior.dispatch))
        self.pending_replacement("ready")
        self.check()
        self.assertEqual(self.leases()[0].session.dispatch, "ctx_old_1")
        with open_project(self.project.database) as store:
            self.assertEqual(store.replacement_request("ctx_old_1"), request)

    def test_a_stalled_switch_does_not_hold_the_check_or_another_ticket(self):
        self.tracking.rows.append(row(2, body="Tier: normal\nKind: backend\nBranch: `task/b`"))
        self.usage({"acct-mac": 100, "acct-mac-2": 0, "acct-spare": 50})
        self.loop.machine = MACHINE | {"limits": {"acct-mac-2": {"sessions": 1}}}
        entered, release, dispatched = Event(), Event(), Event()
        start = self.orca.start_worker

        def launch(**fields):
            if fields["title"].startswith("#1 "):
                entered.set()
                if not release.wait(10):
                    raise AssertionError("the stalled switch was never released")
            result = start(**fields)
            if fields["title"].startswith("#2 "):
                dispatched.set()
            return result

        self.orca.start_worker = launch
        with ThreadPoolExecutor(max_workers=1) as executor:
            check = executor.submit(self.loop.check)
            try:
                self.assertTrue(entered.wait(5))
                records = {record["issue"]: record["state"] for record in check.result(timeout=5)["actions"]}
                self.assertEqual(records, {1: "queued", 2: "starting"})
                self.assertTrue(dispatched.wait(5))
                self.assertEqual(self.leases()[0].session.dispatch, "ctx_old_1")
                self.assertIsNone(self.accounts.check_state(f"switch:{REPO}#1")["result"])
            finally:
                release.set()
        self.jobs.wait(5)

        [record] = [record for record in self.loop.check()["actions"] if record["kind"] == "switch"]
        self.assertTrue(record["state"].endswith(", to acct-mac-2"), record)
        self.assertTrue(record["state"].startswith("started: "), record)
        successor = self.leases()[0].session
        self.assertEqual((successor.account, successor.route), ("acct-mac-2", ROUTE))
        self.assertNotEqual(successor.terminal, "term_old_1")

    def test_a_switch_waits_for_a_briefly_held_replacement_lock(self):
        with replacement_lock(self.project.database, 1, "coder"):
            self.loop.check()
            self.jobs.wait(0.5)
        self.jobs.wait(5)

        self.assertEqual(self.leases()[0].session.account, "acct-mac-2")

    def test_the_same_switch_cannot_replay_a_saved_goal_first_operation(self):
        self.loop.machine = MACHINE | {"goal_first": ["codex"]}
        requests = []

        def interrupt(**fields):
            fields["before_start"]()
            requests.append(fields["request"])
            raise OrcaError("interrupted before launch")

        with patch.object(self.orca, "start_worker", interrupt):
            self.check()
        [request] = requests
        self.clock.now += 61
        with (patch.object(self.orca, "start_worker", wraps=self.orca.start_worker) as launch,
              patch.object(self.orca, "stop_worker", wraps=self.orca.stop_worker) as stop,
              patch.object(self.orca, "close_terminal", wraps=self.orca.close_terminal) as close):
            result = self.check()
            launch.assert_not_called()
            stop.assert_not_called()
            close.assert_not_called()
        self.assertIn("queued", [r["state"] for r in result["actions"] if r["kind"] == "switch"])
        self.assert_uncertain("mac", "goal-first", request)
        self.assertEqual(self.orca.workers, [])
        self.assertEqual(self.leases()[0].session.dispatch, "ctx_old_1")
        with open_project(self.project.database) as store:
            self.assertEqual(store.replacement_request("ctx_old_1"), request)

    def test_ambiguous_launch_waits_for_clearance_before_reusing_the_saved_seat(self):
        progress = self.dir / "roadmap" / "tickets" / "1" / "progress.md"
        progress.parent.mkdir(parents=True)
        start = self.orca.start_worker

        def lost_receipt(**fields):
            start(**fields)
            raise OrcaError("lost launch receipt")

        self.orca.start_worker = lost_receipt
        self.check()
        self.assertEqual(self.leases()[0].session.dispatch, "ctx_old_1")
        self.clock.now += 61
        self.usage({"acct-mac": 100, "acct-mac-2": 100, "acct-spare": 0})
        self.orca.start_worker = start
        with patch.object(self.orca, "start_worker", wraps=start) as launch:
            self.check()
            launch.assert_not_called()
        self.assertEqual(self.leases()[0].session.dispatch, "ctx_old_1")
        [request] = self.orca.starts
        self.assert_uncertain("mac", "dispatch", request)
        with open_project(self.project.database) as store:
            self.assertEqual(store.replacement_request("ctx_old_1"), request)
            store.cancel_replacement(request)
        self.check()

        self.assertEqual(len(self.orca.workers), 1)
        self.assertEqual(self.leases()[0].session.account, "acct-mac-2")
        switched = self.accounts.check_state(f"switch:{REPO}#1")["result"]
        self.assertEqual((switched["to"], switched["route"]), ("acct-mac-2", ROUTE))
        self.assertIn("Account switch: acct-mac -> acct-mac-2", progress.read_text(encoding="utf-8"))

        [record] = [record for record in self.loop.check()["actions"]
                    if record["kind"] == "switch" and record["attempt"] == 1]
        self.assertTrue(record["state"].startswith("started: "), record)
        self.assertTrue(record["state"].endswith(", to acct-mac-2"), record)

    def test_a_confirmed_refusal_releases_capacity_for_the_next_switch_in_the_check(self):
        self.tracking.rows.append(row(2, status="In Progress", body="Tier: normal\nKind: backend\nBranch: `task/b`"))
        self.open_lease(age=60, issue=2)
        self.loop.machine = MACHINE | {"limits": {"acct-mac-2": {"sessions": 1}}}
        start = self.orca.start_worker
        reason = actions.switch_reason

        def launch(**fields):
            if fields["title"].startswith("#1 "):
                error = OrcaError("refused launch")
                error.refused = True
                raise error
            return start(**fields)

        def switch_reason(orca, accounts, lease, *args, **kwargs):
            if lease.issue == 2:
                self.jobs.wait(5)
            return reason(orca, accounts, lease, *args, **kwargs)

        self.orca.start_worker = launch
        with patch.object(actions, "switch_reason", switch_reason):
            self.check()
        self.assertEqual({lease.issue: lease.session.account for lease in self.leases()},
                         {1: "acct-mac", 2: "acct-mac-2"})
        records = {record["issue"]: record["state"] for record in self.loop.check()["actions"]
                   if record["kind"] == "switch" and not record["state"].startswith("waiting")}
        self.assertEqual(records[1], "failed: OrcaError: refused launch")
        self.assertTrue(records[2].startswith("started: "), records)

    def test_unconfirmed_predecessor_exit_is_reported_after_a_committed_switch(self):
        with patch("fleet.loop.run.restart.retire_predecessor", return_value=False):
            self.check()

        records = {record["kind"]: record["state"] for record in self.loop.check()["actions"]}
        self.assertTrue(records["switch"].startswith("started: "), records)
        self.assertEqual(records["switch cleanup"], "failed: predecessor exit could not be confirmed")
        self.assertEqual(self.leases()[0].session.account, "acct-mac-2")
