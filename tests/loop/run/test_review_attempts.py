from unittest.mock import patch

from fleet.loop.run.custody import worker_request
from fleet.orca import Orca, OrcaError
from fleet.orca.adapter import retry_id
from fleet.orca.worker_environment import write_environment
from fleet.store import LeaseSession, custody, open_project, seats

from .support import REPO, ROUTE, row
from .test_quiet_start import grant
from .test_review_rounds import ReviewCase
from .test_rounds import SHA

LATE = ("ctx_late", "term_late")


class ReviewAttemptTest(ReviewCase):
    def test_reviewer_can_renew_as_soon_as_its_environment_is_visible(self):
        renewed = []

        def renew(accounts, terminal, values):
            write_environment(accounts, terminal, values)
            with open_project(self.project.database) as store:
                store.update_lease(1, "reviewer", dispatch=values["FLEET_DISPATCH_ID"], terminal=terminal)
                renewed.append(values["FLEET_DISPATCH_ID"])

        with patch("fleet.orca.worker_environment.write_environment", side_effect=renew):
            self.green()
        self.assertEqual(renewed, [self.reviewer().session.dispatch])
        self.assertEqual(len(self.reviewers()), 1)

    def test_failed_environment_publication_retries_on_the_bound_reviewer(self):
        with patch("fleet.orca.worker_environment.write_environment", side_effect=OSError("binding unavailable")):
            self.green()
            lease = self.reviewer()
            self.assertIsNone(self.accounts.read_worker_environment(lease.session.terminal))

        self.clock.now += 61
        self.check()
        bound = self.accounts.read_worker_environment(lease.session.terminal)
        self.assertEqual(bound["values"]["FLEET_DISPATCH_ID"], lease.session.dispatch)
        self.assertEqual(self.reviewer().session, lease.session)
        self.assertEqual(len(self.reviewers()), 1)

    def attempt(self):
        with open_project(self.project.database) as store:
            return store.review_attempt(1)

    def coder(self, owner=LATE):
        session = LeaseSession(*owner, "mac", "acct-mac", ROUTE, "normal")
        with open_project(self.project.database) as store:
            store.open_lease(1, "coder", repository=REPO, stage="Reviewing", session=session)
        return session

    def lose_first_reply(self):
        orca, original, lost = self.orcas["mac"], self.orcas["mac"].start_worker, []

        def start(**launch):
            started = original(**launch)
            if not lost:
                lost.append(started)
                raise OrcaError("start_worker failed: reply lost")
            return started
        return patch.object(orca, "start_worker", side_effect=start)

    def test_a_coder_seated_before_start_admission_fences_the_loop_reviewer(self):
        orca = self.orcas["mac"]
        launch, shown = orca.start_worker, orca.worker_state.side_effect
        orca.worker_state.side_effect = lambda dispatch, **kwargs: (
            {"projection": {"liveness": {"verdict": "live"}}} if dispatch == LATE[0] else shown(dispatch, **kwargs))

        def seat_coder_before_admission(**kwargs):
            self.coder()
            return launch(**kwargs)

        with patch.object(orca, "start_worker", side_effect=seat_coder_before_admission):
            self.green()
        self.assertEqual(orca.workers, [])
        self.assertEqual([lease.role for lease in self.leases()], ["coder"])
        with open_project(self.project.database) as store:
            store.delete_lease(1, "coder")
        self.clock.now += 61
        self.check()
        [worker] = orca.workers
        self.assertEqual(self.reviewer().session.dispatch, worker["dispatchId"])

    def test_account_refused_before_issue_releases_the_loop_claim(self):
        with patch.object(self.accounts, "admit", return_value=(None, "account held")):
            self.green()
        self.assertEqual(self.orcas["mac"].workers, [])
        self.assertIsNone(self.attempt())
        self.clock.now += 61
        self.check()
        self.assertEqual(self.reviewer().commit, SHA)

    def test_failed_launch_discovery_does_not_leave_a_claim(self):
        with patch("fleet.loop.run.reviews.reviewer_brief", side_effect=OrcaError("brief unavailable")):
            self.green()
        self.assertEqual(self.orcas["mac"].workers, [])
        self.assertIsNone(self.attempt())
        self.clock.now += 61
        self.check()
        self.assertEqual(self.reviewer().commit, SHA)

    def test_incomplete_terminal_show_keeps_the_reviewer_until_connection_is_confirmed(self):
        orca = self.orcas["mac"]
        records = []
        self.loop.log_actions = records.extend
        with patch.object(orca, "show_terminal", return_value={}) as show:
            self.green()
            attempt = self.attempt()
            self.assertEqual(attempt.phase, "starting")
            [worker] = orca.workers
            show.return_value = {"terminal": {"connected": 1}}
            self.clock.now += 61
            self.check()
            self.assertEqual(self.attempt(), attempt)
            self.assertEqual(self.leases(), [])
            self.assertFalse(any(row["state"].startswith("started") for row in records if row["kind"] == "review"))
            self.assertEqual(worker_request(self.accounts, attempt.request), attempt.request)
            show.return_value = {"terminal": {"connected": True}}
            self.clock.now += 121
            self.check()
        self.assertEqual(self.reviewer().session.dispatch, worker["dispatchId"])
        self.assertEqual((self.attempt().request, self.attempt().phase), (attempt.request, "bound"))
        self.assertEqual([start["request"] for start in self.reviewers()], [attempt.request] * 3)
        self.assertEqual(len(orca.workers), 1)

    def test_a_lost_launch_reply_holds_the_attempt_and_the_next_tick_binds_that_worker(self):
        with self.lose_first_reply():
            self.green()
            self.assertEqual((self.attempt().owner, self.attempt().phase, self.leases()), ("loop", "starting", []))
            request = self.attempt().request
            self.coder()
            self.check()
            self.assertEqual(self.attempt().request, request)
            self.assertEqual(len(self.reviewers()), 1)
            with open_project(self.project.database) as store:
                store.delete_lease(1, "coder")
            self.clock.now += 600
            self.check()
        [worker] = self.orcas["mac"].workers
        self.assertEqual(self.reviewer().session.dispatch, worker["dispatchId"])
        self.assertEqual((self.attempt().phase, self.attempt().dispatch), ("bound", worker["dispatchId"]))

    def quiet_grant(self):
        self.tracking.rows.append(row(2, status="In Progress"))
        owner = grant(self, self.project)
        worker_state = self.orcas["mac"].worker_state
        shown = worker_state.side_effect
        worker_state.side_effect = lambda dispatch, **kwargs: (
            {} if dispatch == owner["dispatch"] else shown(dispatch, **kwargs))
        return owner

    def test_an_unissued_reviewer_attempt_waits_through_the_quiet_hold(self):
        self.assert_unissued_attempt_waits(goal_first=False)

    def test_an_unissued_goal_first_reviewer_attempt_waits_through_the_quiet_hold(self):
        self.loop.machine = self.loop.machine | {"goal_first": ("codex",)}
        self.assert_unissued_attempt_waits(goal_first=True)

    def assert_unissued_attempt_waits(self, *, goal_first):
        orca = self.orcas["mac"]

        def fail_before_issue(**launch):
            launch["before_start"]()
            raise OrcaError("connection dropped before issuing worker start")

        with patch.object(orca, "start_worker", side_effect=fail_before_issue) as failed:
            self.green()
        failed.assert_called_once()
        self.assertEqual(failed.call_args.kwargs["goal_first"], goal_first)
        self.assertEqual(bool(failed.call_args.kwargs["operation"]), goal_first)
        attempt = self.attempt()
        self.assertEqual((attempt.phase, self.leases(), orca.workers), ("starting", [], []))
        owner = self.quiet_grant()
        self.clock.now += 61
        with patch.object(orca, "start_worker", wraps=orca.start_worker) as held:
            for _ in range(3):
                self.check()
        held.assert_not_called()
        self.assertEqual(self.attempt(), attempt)
        self.assertEqual(self.reviewers(), [])
        with open_project(self.project.database, clock=self.clock) as store:
            custody.started(store, "window", 2, **owner)
        for _ in range(3):
            self.check()
        self.assertEqual(self.reviewer().commit, SHA)
        [reviewer] = self.reviewers()
        self.assertEqual(reviewer["operation"], failed.call_args.kwargs["operation"])

    def test_a_started_reviewer_is_adopted_during_the_quiet_hold(self):
        orca = self.orcas["mac"]
        with self.lose_first_reply():
            self.green()
        [worker] = orca.workers
        [issued] = orca.starts
        self.assertEqual((self.attempt().phase, self.leases()), ("starting", []))
        orca.request_receipts[(None, retry_id(issued))] = {
            "state": "completed", "method": "orchestration.workerStart",
            "receipt": {"dispatchId": worker["dispatchId"], "accountId": worker["account"],
                        "effects": [{"kind": "terminal", "role": "agent", "id": worker["terminal"]}]},
        }
        self.quiet_grant()
        self.clock.now += 61
        with patch.object(orca, "start_worker", wraps=orca.start_worker) as start:
            self.check()
        start.assert_not_called()
        self.assertEqual(self.reviewer().session.dispatch, worker["dispatchId"])

    def test_a_proven_refusal_releases_the_attempt_and_allows_a_new_start(self):
        self.orcas["mac"].fail_next("start_worker")
        self.green()
        self.assertIsNone(self.attempt())
        self.clock.now += 61
        self.check()
        [worker] = self.orcas["mac"].workers
        self.assertEqual(self.reviewer().session.dispatch, worker["dispatchId"])

    def settle_obsolete_start(self, change):
        orca = self.orcas["mac"]
        with self.lose_first_reply():
            self.green()
        attempt = self.attempt()
        self.assertEqual(attempt.phase, "starting")
        [worker] = orca.workers
        [issued] = orca.starts
        dispatch, terminal = worker["dispatchId"], worker["terminal"]
        receipt = {"state": "completed", "method": "orchestration.workerStart", "receipt": {
            "dispatchId": dispatch, "effects": [{"kind": "terminal", "role": "agent", "id": terminal}],
        }}
        change()
        orca.fail_next("stop_worker")
        with patch.object(orca, "call", create=True, return_value=receipt) as lookup:
            self.clock.now += 61
            self.check()
            pending = self.attempt()
            self.assertEqual((pending.request, pending.phase, self.leases(), worker["state"]),
                             (attempt.request, "starting", [], "ready"))
            self.assertIn(dispatch, self.accounts.reservations(seats.unresolved))
            self.clock.now += 61
            self.check()
        self.assertEqual(worker["state"], "stopped")
        self.assertNotIn(dispatch, {lease.session.dispatch for lease in self.leases()})
        self.assertIn(dispatch, self.accounts.reservations(seats.exits))
        self.assertNotIn(dispatch, self.accounts.reservations(seats.unresolved))
        lookup.assert_any_call("orchestration", "request-show", "--request", retry_id(issued), "--full")
        self.assertEqual([fields for verb, fields in orca.calls if verb == "stop_worker" and fields.get("dispatch") == dispatch],
                         [{"dispatch": dispatch, "terminal": terminal}] * 2)

    def test_a_moved_head_keeps_the_lost_start_until_the_exact_worker_stops(self):
        self.settle_obsolete_start(lambda: setattr(self.remote_head, "return_value", "8" * 40))
        self.assertEqual((self.attempt(), self.leases(), len(self.reviewers())), (None, [], 1))
        self.assertIn("moved from the handed-off", self.ticket().blocked)

    def test_a_changed_run_settles_the_old_worker_before_starting_a_new_one(self):
        self.settle_obsolete_start(lambda: setattr(self.loop, "run_id", "run_rebound"))
        self.clock.now += 61
        self.check()
        old, new = self.orcas["mac"].workers
        self.assertEqual((old["run"], old["state"], new["run"]), ("run_fleet", "stopped", "run_rebound"))
        self.assertEqual(self.reviewer().session.dispatch, new["dispatchId"])

    def test_a_goal_first_start_replays_the_saved_operation_after_a_run_change(self):
        self.loop.machine = self.loop.machine | {"goal_first": ("codex",)}
        orca = self.orcas["mac"]
        start = orca.start_worker

        def launch(**fields):
            return start(**fields) | {"pane": "original_pane", "execution_host": "original_host"}

        def close(*args):
            self.assertEqual(args[:3], ("terminal", "close", "--terminal"))
            orca.close_terminal(args[3])
            return {}

        with patch.object(orca, "start_worker", side_effect=launch), patch.object(orca, "call", side_effect=close) as call:
            with self.lose_first_reply():
                self.green()
            [old] = orca.workers
            [original] = self.reviewers()
            self.assertEqual(self.attempt().phase, "starting")
            self.loop.run_id = "run_rebound"
            self.clock.now += 61
            self.check()
        original_starts = [fields for fields in self.reviewers() if fields["request"] == original["request"]]
        self.assertTrue(original["goal_first"])
        self.assertTrue(original["operation"])
        self.assertEqual([(fields["run"], fields["operation"]) for fields in original_starts],
                         [("run_fleet", original["operation"])] * 2)
        call.assert_any_call("terminal", "close", "--terminal", old["terminal"])
        self.assertEqual(old["state"], "stopped")
        self.assertNotIn(old["dispatchId"], {lease.session.dispatch for lease in self.leases()})

    def test_moved_head_releases_a_lost_goal_first_reply_only_after_proven_absence(self):
        self.loop.machine = self.loop.machine | {"goal_first": ("codex",)}
        orca = self.orcas["mac"]
        with self.lose_first_reply():
            self.green()
        attempt = self.attempt()
        [old] = orca.workers
        [original] = self.reviewers()
        self.remote_head.return_value = new_head = "8" * 40
        self.tracking.branch_heads["task/a"] = new_head
        listing = {"hostScope": {"hostIds": ["host"]}, "terminals": [{"recordedPaneKey": "pane"}]}

        def replay(**fields):
            self.assertEqual(fields["operation"], original["operation"])
            if launches.call_count == 1:
                raise OrcaError("lost replay response", "runtime_timeout")
            return adapter.start_worker(**fields)

        def commands(*args, **options):
            if args[:2] == ("account", "list"):
                return {"codex": {"activeAccountId": original["account"]}}
            if args[:2] == ("agent", "launch"):
                return {"outcome": {"kind": "terminal", "handle": old["terminal"], "paneKey": "pane",
                                    "executionHostId": "host"}, "prompt": {"outcome": "handed-to-terminal"}}
            if args[:2] == ("terminal", "rename"):
                raise OrcaError("stale rename", "terminal_handle_stale")
            self.assertEqual(args[:2], ("terminal", "list"))
            return listing

        adapter = Orca()
        with (patch.object(orca, "start_worker", side_effect=replay) as launches,
              patch.object(adapter, "call", side_effect=commands),
              patch("fleet.orca.adapter.require_codex_wrapper")):
            for count in (1, 2):
                self.clock.now += 61
                self.check()
                self.assertEqual(launches.call_count, count)
                self.assertEqual(self.attempt(), attempt)
                self.assertEqual(worker_request(self.accounts, attempt.request), original["request"])
            listing["terminals"].clear()
            self.clock.now += 61
            self.check()
            self.assertEqual(launches.call_count, 3)
        self.assertIsNone(self.attempt())
        self.assertNotEqual(worker_request(self.accounts, attempt.request), original["request"])
        self.assertEqual(self.leases(), [])
        with open_project(self.project.database) as store, store._transaction(immediate=True):
            store._connection.execute("UPDATE tickets SET head_sha = ?, blocked = NULL, state = 'ci_green'", (new_head,))
        self.clock.now += 61
        self.check()
        self.assertEqual(self.reviewer().commit, new_head)
        self.assertNotEqual(self.reviewer().session.dispatch, old["dispatchId"])
