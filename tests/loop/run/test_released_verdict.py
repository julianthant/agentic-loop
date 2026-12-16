from unittest.mock import patch

from fleet.cli.release import release_ticket
from fleet.cli.start import Controls, Refused
from fleet.loop.run import reviews, rounds
from fleet.orca import OrcaError
from fleet.orca.adapter import retry_id
from fleet.store import LeaseSession, open_project, seats

from .support import REPO, ROUTE
from .test_review_rounds import FINDING
from .test_rounds import BRANCH, run
from .test_verdict_settlement import NEXT, SHA, VerdictCase

SAME_HEAD = {"adopt": {"PUSH": "push", "FIX": "fix"}}
NEW_HEAD = {"adopt": "reviewing"}


class ReleasedVerdictTest(VerdictCase):
    def routed(self, verdict):
        self.green()
        self.assertTrue(self.verdict(verdict)["accepted"])
        self.ticks()
        with open_project(self.project.database) as store:
            stored = store.canonical_verdict(REPO, 1, SHA)
        self.assertEqual((stored.verdict, bool(stored.routed)), (verdict, True))
        return len(self.reviewers())

    def release(self, *, restored=False):
        controls = Controls(self.loop.machine, self.project, "mac", self.tracking, self.accounts)
        orca = self.orcas["mac"]

        def write_card(tracking, repo, number, field, value, operation):
            tracking.write_card(repo, number, field, value)
            return False

        with (patch.object(Controls, "orca", lambda _self, host=None: orca),
              patch("fleet.cli.release.write_card", write_card),
              patch("fleet.cli.release.GitHub")):
            result = release_ticket(controls, 1, "requeue the round", "released-1")
        with open_project(self.project.database) as store:
            record = store.release_receipt(result["operation"])
            if restored:
                state = store.ticket_round(REPO, 1)
                self.assertEqual((state.state, state.head_sha, state.branch), ("ci_green", SHA, BRANCH))
                self.assertEqual((state.worktree, state.coder_route), (str(self.worktree), ROUTE))
            else:
                self.assertIsNone(store.ticket_round(REPO, 1))
        self.assertEqual((record["rule"], record["finished"]), ("adopt", True))
        return record

    def test_release_retries_a_stale_reviewer_until_its_dispatch_is_absent(self):
        self.green()
        session = self.reviewer().session
        orca = self.orcas["mac"]
        identity = (session.dispatch, session.host, session.terminal)
        listing = {"hostScope": {"hostIds": ["local"]}, "terminals": [
            {"handle": "moved", "dispatchId": session.dispatch}]}
        stale = OrcaError("stale", "terminal_handle_stale")
        with (patch.object(orca, "stop_worker", side_effect=stale),
              patch.object(orca, "show_terminal", side_effect=stale),
              patch.object(orca, "call", return_value=listing) as call):
            with self.assertRaises(Refused):
                self.release()
            self.assertEqual(self.reviewer().session, session)
            self.assertFalse(self.accounts.reservations(seats.verified_exit, *identity))
            listing["terminals"] = []
            self.release()
            self.release()
        call.assert_called_with("terminal", "list", "--worktree", f"path:{self.worktree}", "--limit", "1000")
        self.assertTrue(self.accounts.reservations(seats.verified_exit, *identity))
        self.assertEqual(self.leases(), [])

    def test_local_listing_distinguishes_a_moved_reviewer_pane_from_an_unrelated_shell(self):
        orca = self.orcas["mac"]
        start = orca.start_worker
        with patch.object(orca, "start_worker", side_effect=lambda **kw: start(**kw) | {"pane": "tab:leaf"}):
            self.green()
        session = self.reviewer().session
        row = {"handle": "different", "tabId": "tab", "leafId": "leaf", "executionHostId": "local"}
        scope = {"hostIds": ["local"], "omittedHostIds": ["remote"], "omittedHostSelectors": ["paired"]}
        listing = {"hostScope": scope, "terminals": [row], "truncated": False}
        stale = OrcaError("stale", "terminal_handle_stale")
        with (patch.object(orca, "stop_worker", side_effect=stale),
              patch.object(orca, "show_terminal", side_effect=stale),
              patch.object(orca, "call", return_value=listing)):
            with self.assertRaises(Refused):
                self.release()
            self.assertEqual(self.reviewer().session, session)
            row["leafId"] = "shell"
            with patch.dict(self.loop.machine["accounts"], local_host="other"), self.assertRaises(Refused):
                self.release()
            self.release()
        self.assertTrue(self.accounts.reservations(seats.verified_exit, session.dispatch, session.host, session.terminal))

    def test_starting_attempt_without_intent_replaces_a_stale_local_pane_once(self):
        self.loop.machine = self.loop.machine | {"goal_first": ("codex",)}
        orca = self.orcas["mac"]
        start = orca.start_worker
        with patch.object(orca, "start_worker", side_effect=lambda **kw: start(**kw) | {"pane": "tab:leaf"}):
            self.green()
        old = self.reviewer().session
        state = self.ticket()
        request = rounds.request_key(state, old.dispatch)
        with open_project(self.project.database) as store:
            self.assertTrue(store.claim_loop_review(state, request, old))
            self.assertTrue(store.admit_loop_review(state, request, old))
            with store._transaction(immediate=True):
                store._connection.execute("UPDATE leases SET updated_at = 0, harness = NULL WHERE role = 'reviewer'")
        orca.workers[0]["state"] = "stopped"

        def commands(*args, **kwargs):
            if args[:2] == ("terminal", "close") and args[3] == old.terminal:
                raise OrcaError("stale", "terminal_handle_stale")
            self.assertEqual(args[:2], ("terminal", "list"))
            return {"hostScope": {"hostIds": ["local"], "omittedHostIds": ["paired"],
                                  "omittedHostSelectors": ["remote"]}, "terminals": [], "truncated": False}

        with patch.object(orca, "call", side_effect=commands):
            self.ticks()
        self.assertTrue(self.accounts.reservations(seats.verified_exit, old.dispatch, old.host, old.terminal))
        self.assertNotEqual(self.reviewer().session.dispatch, old.dispatch)
        self.assertEqual((self.reviewer().commit, len(self.reviewers())), (SHA, 2))

    def test_release_keeps_a_lost_reviewer_start_until_the_loop_proves_its_exit(self):
        orca = self.orcas["mac"]
        start = orca.start_worker

        def lost(**launch):
            start(**launch)
            raise OrcaError("start_worker failed: reply lost")

        def attempt():
            with open_project(self.project.database) as store:
                return store.review_attempt(1)

        with patch.object(orca, "start_worker", side_effect=lost):
            self.green()
        [worker] = orca.workers
        [issued] = orca.starts
        pending = attempt()
        self.assertEqual((pending.phase, self.leases()), ("starting", []))
        with self.assertRaisesRegex(Refused, "reviewer start is still unproven"):
            self.release()
        self.assertEqual((attempt(), worker["state"]), (pending, "ready"))
        orca.request_receipts[(None, retry_id(issued))] = {
            "state": "completed", "method": "orchestration.workerStart",
            "receipt": {"dispatchId": worker["dispatchId"], "accountId": worker["account"],
                        "effects": [{"kind": "terminal", "role": "agent", "id": worker["terminal"]}]},
        }
        self.clock.now += 61
        self.check()
        self.assertEqual((attempt(), worker["state"]), (None, "stopped"))
        self.release()

    def test_release_recovers_a_lost_goal_first_start_through_its_original_operation(self):
        def reused():
            with open_project(self.project.database) as store:
                store.own_worktree(1, "mac", str(self.dir / "another"), "task/another")

        self.recover_goal_first_release(reused)

    def test_a_release_saved_without_its_worktree_recovers_from_the_one_the_ticket_owns(self):
        def forgotten():
            with open_project(self.project.database) as store, store._transaction(immediate=True):
                store._connection.execute("UPDATE release_operations SET holds = json_remove(holds, '$.worktree')")

        self.recover_goal_first_release(forgotten)

    def recover_goal_first_release(self, change):
        self.loop.machine = self.loop.machine | {"goal_first": ("codex",)}
        orca = self.orcas["mac"]
        start = orca.start_worker
        replies = [OrcaError("lost launch reply", "runtime_timeout"), OrcaError("lost replay reply", "runtime_timeout")]

        def launch(**fields):
            started = start(**fields) | {"pane": "tab:leaf", "execution_host": "local"}
            if "reviewer" in fields["title"] and replies:
                raise replies.pop(0)
            return started

        def commands(*args, **_):
            if args[:2] != ("terminal", "close"):
                raise OrcaError("unavailable")
            orca.close_terminal(args[3])
            return {}

        def attempt():
            with open_project(self.project.database) as store:
                return store.review_attempt(1)

        with patch.object(orca, "start_worker", side_effect=launch), patch.object(orca, "call", side_effect=commands):
            self.green()
            [worker], [original], pending = orca.workers, self.reviewers(), attempt()
            self.assertEqual((pending.phase, bool(original["operation"])), ("starting", True))
            with self.assertRaisesRegex(Refused, "reviewer start is still unproven"):
                self.release()
            change()
            self.clock.now += 61
            self.check()
            self.assertEqual((replies, attempt(), worker["state"]), ([], pending, "ready"))
            with self.assertRaisesRegex(Refused, "reviewer start is still unproven"):
                self.release()
            self.clock.now += 61
            self.check()
            self.assertEqual((attempt(), worker["state"]), (None, "stopped"))
            self.release()
        self.assertEqual([(fields["operation"], fields["worktree"]) for fields in self.reviewers()],
                         [(original["operation"], str(self.worktree))] * 3)
        self.assertFalse([lease for lease in self.leases() if lease.role == "reviewer"])

    def test_release_of_a_bound_reviewer_without_a_round_starts_one_fresh_review_on_the_same_head(self):
        self.loop.machine = self.loop.machine | {"goal_first": ("codex",)}
        self.green()
        old = self.reviewer().session
        with open_project(self.project.database) as store, store._transaction(immediate=True):
            store._connection.execute("DELETE FROM tickets WHERE issue = 1")
            self.assertEqual(store.review_attempt(1).phase, "bound")
        orca = self.orcas[old.host]
        listing = {"hostScope": {"hostIds": ["local"], "omittedHostIds": ["paired"]}, "terminals": []}
        with (patch.object(orca, "show_terminal", side_effect=OrcaError("stale", "terminal_handle_stale")),
              patch.object(orca, "call", return_value=listing)):
            self.release(restored=True)
            self.release(restored=True)
        with open_project(self.project.database) as store:
            self.assertIsNone(store.review_attempt(1))
        self.assertTrue(self.accounts.reservations(seats.verified_exit, old.dispatch, old.host, old.terminal))
        self.assertNotIn((1, "status", "Todo"), self.tracking.cards)
        self.assertEqual(self.coders(), [])
        self.ticks()
        new = self.reviewer()
        self.assertNotEqual(new.session.dispatch, old.dispatch)
        self.assertEqual(new.commit, SHA)
        self.ticks()
        self.assertEqual(self.reviewer().session, new.session)
        self.assertEqual(len(self.reviewers()), 2)

    def test_verdict_waits_for_covered_absence_after_terminal_not_found(self):
        self.loop.machine = self.loop.machine | {"goal_first": ("codex",)}
        self.green()
        session = self.reviewer().session
        self.assertTrue(self.verdict("FIX")["accepted"])
        orca = self.orcas["mac"]
        identity = (session.dispatch, session.host, session.terminal)
        listing = {"hostScope": {"hostIds": ["local"], "omittedHostIds": ["remote"],
                                 "omittedHostSelectors": ["paired"]}, "terminals": [], "truncated": True}
        with (patch.object(orca, "show_terminal", side_effect=OrcaError("missing", "terminal_not_found")),
              patch.object(orca, "call", return_value=listing)):
            self.ticks()
            self.assertEqual(self.reviewer().session, session)
            self.assertFalse(self.accounts.reservations(seats.verified_exit, *identity))
            listing["truncated"] = False
            self.check()
        self.assertTrue(self.accounts.reservations(seats.verified_exit, *identity))
        self.ticks()
        self.assertEqual((self.ticket().fix_rounds, len(self.coders())), (1, 1))

    def test_verdict_keeps_the_lease_on_host_or_listing_failure(self):
        self.green()
        self.verdict("FIX")
        lease = self.reviewer()
        session = lease.session
        orca = self.orcas[session.host]
        with patch.object(orca, "stop_worker", side_effect=OrcaError("stale", "terminal_handle_stale")) as stop:
            with patch.object(self.loop, "_down", return_value={session.host}):
                self.assertEqual(reviews.finish(self.loop, self.project, lease), "waiting: host down")
                stop.assert_not_called()
            with patch.object(orca, "call", side_effect=OrcaError("offline", "runtime_timeout")):
                self.assertEqual(reviews.finish(self.loop, self.project, lease), "waiting: reviewer exit unconfirmed")
        self.assertEqual(self.reviewer().session, session)
        self.assertFalse(self.accounts.reservations(seats.verified_exit, session.dispatch, session.host, session.terminal))

    def test_timed_out_stop_settles_from_the_matching_worker_exit(self):
        self.green()
        self.verdict("FIX")
        lease = self.reviewer()
        session = lease.session
        orca = self.orcas[session.host]
        orca.fail_next("stop_worker", code="runtime_timeout")
        self.assertEqual(reviews.finish(self.loop, self.project, lease), "waiting: reviewer exit unconfirmed")
        stopped = {"worker": {"state": "stopped", "agentTerminalHandle": session.terminal}}
        with patch.object(orca, "worker_state", return_value=stopped), patch.object(orca, "show_terminal") as show:
            reviews.finish(self.loop, self.project, lease)
            show.assert_not_called()
        self.assertTrue(self.accounts.reservations(seats.verified_exit, session.dispatch, session.host, session.terminal))
        self.assertEqual(self.leases(), [])

    def test_release_retries_a_timed_out_stop_from_the_matching_worker_exit(self):
        self.green()
        session = self.reviewer().session
        orca = self.orcas[session.host]
        orca.fail_next("stop_worker", code="runtime_timeout")
        with self.assertRaises(Refused):
            self.release()
        stopped = {"worker": {"state": "stopped", "agentTerminalHandle": session.terminal}}
        with patch.object(orca, "worker_state", return_value=stopped), patch.object(orca, "show_terminal") as show:
            self.release()
            show.assert_not_called()
        self.assertTrue(self.accounts.reservations(seats.verified_exit, session.dispatch, session.host, session.terminal))
        self.assertEqual(self.leases(), [])

    def test_a_stale_unbound_reviewer_retires_when_the_branch_moves(self):
        orca = self.orcas["mac"]
        start = orca.start_worker

        def slow(**launch):
            started = start(**launch)
            self.remote_head.return_value = NEXT
            return started

        listing = {"hostScope": {"hostIds": ["local"]}, "terminals": []}
        self.push()
        self.runs(run(conclusion="success"))
        self.check()
        with (patch.object(orca, "start_worker", side_effect=slow),
              patch.object(orca, "stop_worker", side_effect=OrcaError("stale", "terminal_handle_stale")),
              patch.object(orca, "call", return_value=listing)):
            self.check()
            self.check()
        [worker] = orca.workers
        self.assertTrue(self.accounts.reservations(seats.verified_exit, worker["dispatchId"], "mac", worker["terminal"]))
        with open_project(self.project.database) as store:
            self.assertIsNone(store.review_attempt(1))
        self.assertEqual(self.leases(), [])

    def handoff(self, sha):
        session = LeaseSession("ctx_released", "term_released", "mac", "acct-mac", ROUTE, "normal")
        with open_project(self.project.database, accounts=self.loop.machine["accounts"]) as store:
            store.open_lease(1, "coder", repository=REPO, stage="Coding", session=session)
        self.tracking.branch_heads = {BRANCH: sha}
        self.runs(run(sha=sha, conclusion="success"))
        self.push(sha, owner=(session.dispatch, session.terminal))
        self.assertEqual((self.ticket().state, self.ticket().head_sha), ("ci_pending", sha))

    def test_an_unchanged_head_adopts_a_routed_push_without_a_new_reviewer(self):
        before = self.routed("PUSH")
        rule = self.release()["rule"]
        self.handoff(SHA)
        self.check()
        self.assertEqual(self.ticket().state, SAME_HEAD[rule]["PUSH"])
        self.assertEqual(self.ticket().fix_rounds, 0)
        self.assertFalse([lease for lease in self.leases() if lease.role == "reviewer"])
        self.assertEqual(len(self.reviewers()), before)

    def test_an_unchanged_head_adopts_a_routed_fix_without_counting_it_again(self):
        before = self.routed("FIX")
        rule = self.release()["rule"]
        self.handoff(SHA)
        self.assertEqual(self.ticket().fix_rounds, 0)
        self.check()
        self.assertEqual(self.ticket().state, SAME_HEAD[rule]["FIX"])
        self.assertEqual((self.ticket().fix_rounds, self.ticket().blocked), (0, None))
        self.check()
        self.assertEqual(self.ticket().fix_rounds, 0)
        self.assertNotIn("FIX rounds", self.ticket().blocked or "")
        self.assertEqual(len(self.reviewers()), before)
        self.assertIn(self.ticket().state, ("fix", "coding"))
        self.assertIn(FINDING, self.coders()[-1]["brief"])

    def test_a_released_round_on_a_new_head_starts_a_new_review(self):
        self.routed("PUSH")
        rule = self.release()["rule"]
        before = len(self.reviewers())
        self.handoff(NEXT)
        self.ticks()
        self.assertEqual(self.ticket().state, NEW_HEAD[rule])
        self.assertEqual(self.reviewer().commit, NEXT)
        self.assertNotIn(self.ticket().state, ("push", "fix"))
        self.assertGreater(len(self.reviewers()), before)
