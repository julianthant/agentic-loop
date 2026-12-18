import ast
from itertools import product
from pathlib import Path
from threading import Event, get_ident
from unittest.mock import patch

from fleet.github.client import GitHubError
from fleet.loop.run import reviews, settlement
from fleet.loop.run.inputs import TrackingError
from fleet.orca import OrcaError
from fleet.store import LeaseSession, open_project

from .support import REPO, row
from .test_review_rounds import FINDING, OTHER
from .test_rounds import SHA, run
from .test_verdict_settlement import NEXT, READY, URL, VerdictCase, trusted

ROOT = Path(__file__).resolve().parents[3]
FIX = f"REVIEW VERDICT: FIX {SHA}\nTier: normal\n\n{FINDING}"
DIFFERENT_FIX = f"REVIEW VERDICT: FIX {SHA}\nTier: normal\n\n1. Another finding."


class VerdictReconciliationTest(VerdictCase):
    def test_a_verdict_published_before_admission_settles_without_a_reviewer(self):
        self.handed_off_green()

        def publish_then_report(repo, branch):
            if not self.thread:
                self.thread.append(trusted(READY))
            return SHA
        self.remote_head.side_effect = publish_then_report
        self.ticks()
        self.check()
        self.assertEqual((self.ticket().state, self.ticket().fix_rounds), ("push", 0))
        self.assertEqual((self.orcas["mac"].workers, self.leases(), self.attempt()), ([], [], None))

    def test_a_verdict_published_during_the_launch_stops_the_reviewer_and_routes_once(self):
        self.handed_off_green()
        orca = self.orcas["mac"]
        launch = orca.start_worker

        def launch_then_publish(**kwargs):
            started = launch(**kwargs)
            self.thread.append(trusted(f"REVIEW VERDICT: FIX {SHA}\nTier: normal\n\n{FINDING}"))
            return started
        with patch.object(orca, "start_worker", side_effect=launch_then_publish):
            self.ticks()
            self.check()
        self.assertEqual(len([worker for worker in orca.workers if worker["state"] == "stopped"]), 1)
        self.assertEqual((self.ticket().fix_rounds, self.attempt()), (1, None))
        self.assertEqual([lease.role for lease in self.leases()], ["coder"])
        self.assertEqual(len(self.reviewers()), 1)

    def test_a_verdict_observed_after_the_bind_head_lookup_stops_the_reviewer(self):
        self.handed_off_green()
        orca = self.orcas["mac"]

        def publish_once_launched(repo, branch):
            if orca.workers and not self.thread:
                self.thread.append(trusted(f"REVIEW VERDICT: FIX {SHA}\nTier: normal\n\n{FINDING}"))
            return SHA
        self.remote_head.side_effect = publish_once_launched
        self.ticks()
        self.check()
        self.assertEqual(len([worker for worker in orca.workers if worker["state"] == "stopped"]), 1)
        self.assertEqual((self.ticket().fix_rounds, self.attempt(), len(self.reviewers())), (1, None, 1))
        self.assertEqual([lease.role for lease in self.leases()], ["coder"])

    def test_a_pending_round_holds_a_conflict_at_once_and_routes_only_after_green(self):
        self.thread += [trusted(f"REVIEW VERDICT: FIX {SHA}\nTier: normal\n\n{FINDING}"), trusted(READY)]
        self.push()
        self.check()
        self.assertEqual(self.ticket().state, "ci_pending")
        self.assertIn("disagree", self.ticket().blocked)
        self.thread.pop()
        self.check()
        self.assertEqual((self.ticket().state, self.ticket().blocked, self.ticket().fix_rounds),
                         ("ci_pending", None, 0))
        self.runs(run(conclusion="success"))
        self.ticks()
        self.assertEqual((self.ticket().fix_rounds, self.reviewers()), (1, []))

    def publication_read_alone_sees(self, comment):
        self.handed_off_green()
        session = self.open_legacy_reviewer()
        self.assertEqual(self.cli("FIX", session)[0], 0)
        publish, read, seen = settlement.publish, self.tracking.fresh_issue, []

        def only_the_publication_read_sees_it(*args):
            self.thread.append(trusted(comment))
            try:
                return publish(*args)
            finally:
                self.thread.pop()
                seen.append(get_ident())

        def fail_after_publication(repo, number):
            if get_ident() in seen:
                raise TrackingError("tracking unavailable")
            row = read(repo, number)
            return {**row, "comments": list(row.get("comments") or [])}
        with (patch("fleet.loop.run.settlement.publish", side_effect=only_the_publication_read_sees_it),
              patch.object(self.tracking, "fresh_issue", side_effect=fail_after_publication)):
            self.check()
        self.comment.assert_not_called()
        self.assertEqual(self.bodies(), [])
        self.assertIn("disagree", self.ticket().blocked)
        self.settled(state="ci_green", fix_rounds=0)
        self.assertEqual(self.reviewer().session, session)

    def test_a_push_seen_only_by_the_publication_read_holds_in_the_same_check(self):
        self.publication_read_alone_sees(READY)

    def test_other_findings_seen_only_by_the_publication_read_hold_in_the_same_check(self):
        self.publication_read_alone_sees(DIFFERENT_FIX)

    def conflict_during_post(self, conflict):
        self.handed_off_green()
        self.assertEqual(self.cli("FIX", self.open_legacy_reviewer())[0], 0)

        def publish(repo, number, body, *, by):
            self.thread.append(trusted(conflict))
            return self.post(repo, number, body, by=by)

        read = self.tracking.fresh_issue
        with patch.object(self.tracking, "fresh_issue", side_effect=lambda *args: {**read(*args),
                          "comments": list(self.thread)}), patch.object(self.comment, "side_effect", publish):
            self.check()
        self.comment.assert_called_once()
        self.assertIn("disagree", self.ticket().blocked)
        self.settled(state="ci_green", fix_rounds=0)
        self.assertEqual(self.reviewer().stage, "Verdict")
        with open_project(self.project.database) as store:
            self.assertEqual(store.canonical_verdict(REPO, 1, SHA).url, URL)

    def test_a_push_during_a_successful_post_holds_the_round(self):
        self.conflict_during_post(READY)

    def test_different_findings_during_a_successful_post_hold_the_round(self):
        self.conflict_during_post(DIFFERENT_FIX)

    def test_conflicting_comments_replace_the_ambiguous_publication_hold(self):
        self.handed_off_green()
        session = self.open_legacy_reviewer()
        self.assertEqual(self.cli("FIX", session)[0], 0)
        with self.transport(GitHubError("comment reply lost")) as command:
            self.check()
            self.clock.now += 600
            self.check()
        command.assert_called_once()
        self.assertIn("publication", self.ticket().blocked)
        self.thread += [trusted(FIX, URL), trusted(READY)]
        self.check()
        self.assertIn("disagree", self.ticket().blocked)
        self.settled(state="ci_green", fix_rounds=0)
        self.assertEqual(self.reviewer().session, session)

    def other_ticket_takes_the_only_seat(self, *, settle_first):
        self.loop.machine = self.loop.machine | {"limits": {"acct-mac": {"sessions": 1}}}
        self.handed_off_green()
        self.open_lease(age=0, issue=2)
        session = next(lease.session for lease in self.leases() if lease.issue == 2)
        self.tracking.rows.append(row(2, "In Progress", "Tier: normal\nBranch: `task/b`"))
        with open_project(self.project.database) as store:
            store.complete_round(REPO, 2, dispatch=session.dispatch, terminal=session.terminal,
                                 branch="task/b", worktree=str(self.worktree), pushed=NEXT)
        self.runs(run(conclusion="success"), run(NEXT, "task/b", "success", 102))
        self.remote_head.side_effect = lambda repo, branch: SHA if branch == "task/a" else NEXT
        with patch("fleet.loop.run.reviews.pick", return_value="waiting: no reviewer seat"):
            self.ticks()
        self.thread.append(trusted(READY))
        read, submit, launch = self.tracking.fresh_issue, self.jobs.submit, self.orcas["mac"].start_worker
        release, started, settled = Event(), Event(), Event()

        def read_after_other_launch(repo, issue):
            if issue == 1 and not settle_first:
                release.wait(5)
            return read(repo, issue)

        def submit_ordered(key, work, **kwargs):
            def settle():
                try:
                    return work()
                finally:
                    settled.set()
            if settle_first and key[:3] == (REPO, "verdict", 1):
                queued = submit(key, settle, **kwargs)
                self.assertTrue(settled.wait(5))
                return queued
            return submit(key, work, **kwargs)

        def note_launch(**kwargs):
            result = launch(**kwargs)
            started.set()
            return result

        with (patch.object(self.tracking, "fresh_issue", side_effect=read_after_other_launch),
              patch.object(self.jobs, "submit", side_effect=submit_ordered),
              patch.object(self.orcas["mac"], "start_worker", side_effect=note_launch),
              patch("fleet.loop.run.reviews.pick", wraps=reviews.pick) as pick):
            self.loop.check()
            try:
                self.assertTrue(started.wait(5))
                self.assertEqual([call.args[2].issue for call in pick.call_args_list], [2])
            finally:
                release.set()
                self.jobs.wait(5)
        self.assertEqual((self.ticket().state, self.reviewer().issue, len(self.reviewers())), ("push", 2, 1))

    def test_a_slow_verdict_read_leaves_the_only_seat_for_the_other_ticket(self):
        self.other_ticket_takes_the_only_seat(settle_first=False)

    def test_a_verdict_settled_before_seat_selection_leaves_the_seat_for_the_other_ticket(self):
        self.other_ticket_takes_the_only_seat(settle_first=True)

    def test_a_ticket_with_a_public_verdict_never_reaches_seat_selection(self):
        self.push()
        self.thread.append(trusted(READY))
        self.runs(run(conclusion="success"))
        with patch("fleet.loop.run.reviews.pick", side_effect=reviews.pick) as seat:
            self.ticks()
        seat.assert_not_called()
        self.settled(state="push", fix_rounds=0)
        self.assertEqual(self.orcas["mac"].workers, [])

    def test_a_public_verdict_settles_while_every_reviewer_seat_is_taken(self):
        self.handed_off_green()
        self.thread.append(trusted(READY))
        with patch("fleet.loop.run.reviews.pick", return_value="waiting: no reviewer seat"):
            self.ticks()
        self.settled(state="push", fix_rounds=0)
        self.assertEqual(self.orcas["mac"].workers, [])

    def saved_receipt_then(self, comment):
        self.handed_off_green()
        session = self.open_legacy_reviewer()
        self.remote_head.side_effect = GitHubError("GitHub is down")
        self.assertEqual(self.cli("FIX", session)[0], 0)
        self.check()
        with open_project(self.project.database) as store:
            self.assertIsNotNone(store.canonical_verdict(REPO, 1, SHA).url)
        self.thread.append(trusted(comment))
        self.remote_head.side_effect = None
        self.ticks()
        self.settled(state="ci_green", fix_rounds=0)
        self.assertIn("disagree", self.ticket().blocked)
        self.assertEqual(self.reviewer().session, session)

    def test_a_saved_receipt_is_reconciled_with_a_later_push_comment(self):
        self.saved_receipt_then(READY)

    def test_a_saved_receipt_is_reconciled_with_later_different_findings(self):
        self.saved_receipt_then(f"REVIEW VERDICT: FIX {SHA}\nTier: normal\n\n1. Another finding.")

    def test_a_disagreement_held_at_green_ci_clears_once_one_comment_is_removed(self):
        self.thread += [trusted(f"REVIEW VERDICT: FIX {SHA}\nTier: normal\n\n{FINDING}"), trusted(READY)]
        self.push()
        self.runs(run(conclusion="success"))
        self.check()
        self.assertIn("disagree", self.ticket().blocked)
        self.thread.pop()
        self.ticks()
        self.assertEqual((self.ticket().blocked, self.ticket().fix_rounds, self.reviewers()), (None, 1, []))
        self.assertEqual(len(self.coders()), 1)

    def test_a_disagreement_held_before_admission_clears_once_one_comment_is_corrected(self):
        self.handed_off_green()
        self.thread += [trusted(f"REVIEW VERDICT: FIX {SHA}\nTier: normal\n\n{FINDING}"), trusted(READY)]
        self.check()
        self.assertIn("disagree", self.ticket().blocked)
        self.thread[1] = trusted(f"REVIEW VERDICT: FIX {SHA}\nTier: normal\n\n{FINDING}")
        self.ticks()
        self.assertEqual((self.ticket().blocked, self.ticket().fix_rounds, self.reviewers()), (None, 1, []))

    def test_a_disagreement_hold_with_both_comments_removed_starts_one_reviewer(self):
        self.handed_off_green()
        self.thread += [trusted(f"REVIEW VERDICT: FIX {SHA}\nTier: normal\n\n{FINDING}"), trusted(READY)]
        self.check()
        self.assertIn("disagree", self.ticket().blocked)
        self.thread.clear()
        self.ticks()
        self.assertEqual((self.ticket().blocked, self.ticket().state, len(self.reviewers())), (None, "reviewing", 1))

    def attempt(self):
        with open_project(self.project.database) as store:
            return store.review_attempt(1)

    def lost_start_with_a_public_fix(self):
        orca, original, lost = self.orcas["mac"], self.orcas["mac"].start_worker, []

        def start(**launch):
            started = original(**launch)
            if not lost:
                lost.append(started)
                raise OrcaError("start_worker failed: reply lost")
            return started
        with patch.object(orca, "start_worker", side_effect=start):
            self.handed_off_green()
            for _ in range(4):
                if self.attempt() is None:
                    self.check()
        self.assertEqual(self.attempt().phase, "starting")
        [worker] = orca.workers
        [issued] = orca.starts
        self.thread.append(trusted(f"REVIEW VERDICT: FIX {SHA}\nTier: normal\n\n{FINDING}"))
        receipt = {"state": "completed", "method": "orchestration.workerStart", "receipt": {
            "dispatchId": worker["dispatchId"], "effects": [{"kind": "terminal", "role": "agent", "id": worker["terminal"]}],
        }}
        return orca, worker, patch.object(orca, "call", create=True, return_value=receipt)

    def test_a_lost_reviewer_start_is_stopped_before_a_public_fix_routes(self):
        orca, worker, lookup = self.lost_start_with_a_public_fix()
        orca.fail_next("stop_worker")
        with lookup:
            self.clock.now += 61
            self.check()
            self.assertEqual((self.ticket().state, self.ticket().fix_rounds, self.coders()), ("ci_green", 0, []))
            self.assertEqual(self.attempt().phase, "starting")
            for _ in range(3):
                self.clock.now += 61
                self.check()
        self.assertEqual(worker["state"], "stopped")
        self.assertIsNone(self.attempt())
        self.assertEqual((self.ticket().fix_rounds, len(self.coders())), (1, 1))
        coder = next(lease for lease in self.leases() if lease.role == "coder").session
        self.push(NEXT, owner=(coder.dispatch, coder.terminal))
        self.assertEqual((self.ticket().state, self.ticket().head_sha), ("ci_pending", NEXT))

    def test_a_refused_stop_keeps_the_lost_start_and_routes_nothing(self):
        orca, worker, lookup = self.lost_start_with_a_public_fix()
        with lookup, patch.object(orca, "stop_worker", side_effect=OrcaError("stop refused")):
            for _ in range(4):
                self.clock.now += 61
                self.check()
        self.assertEqual((self.ticket().state, self.ticket().fix_rounds, self.coders()), ("ci_green", 0, []))
        self.assertEqual((self.attempt().phase, worker["state"]), ("starting", "ready"))

    def snapshot(self, store):
        return [sorted(tuple(row) for row in store._connection.execute(f"SELECT * FROM {table}"))
                for table in ("tickets", "verdicts", "leases", "review_attempts")]

    def test_reconcile_verdict_decides_every_case_once(self):
        self.handed_off_green()
        session = LeaseSession("ctx_verdict", "term_verdict", "mac", "acct-mac", OTHER, "normal")
        comments = {"none": [], "agree": [("FIX", FINDING, URL)], "verdict": [("PUSH", "Ready.", URL)],
                    "findings": [("FIX", "1. Other.", URL)], "self": [("FIX", FINDING, URL), ("PUSH", "Ready.", URL)]}
        with open_project(self.project.database) as store:
            base = store.ticket_round(REPO, 1)
            for canonical, comment, head, custody in product(("none", "unpublished", "published"), comments,
                                                             (None, SHA, NEXT), ("none", "starting", "verdict")):
                with self.subTest(canonical=canonical, comments=comment, head=head, custody=custody):
                    connection = store._connection
                    for table in ("verdicts", "leases", "review_attempts"):
                        connection.execute(f"DELETE FROM {table}")
                    connection.execute("UPDATE tickets SET state = 'ci_green', blocked = NULL, fix_rounds = 0, "
                                       "notes = NULL")
                    if canonical != "none":
                        connection.execute("INSERT INTO verdicts VALUES (?, 1, ?, 'FIX', ?, 1, 'normal', 'legacy', "
                                           "NULL, NULL, NULL, ?, 0, 0)",
                                           (REPO, SHA, FINDING, URL if canonical == "published" else None))
                    if custody == "starting":
                        connection.execute("INSERT INTO review_attempts VALUES (1, ?, 'req', 'loop', NULL, NULL, "
                                           "'starting')", (SHA,))
                    if custody == "verdict":
                        store.open_lease(1, "reviewer", repository=REPO, stage="Verdict", session=session, commit=SHA)
                    connection.commit()
                    passed = session if custody == "verdict" else None
                    outcome = store.reconcile_verdict(base, head, comments[comment], passed)
                    after = self.snapshot(store)
                    self.assertEqual(outcome, expected_outcome(canonical, comment, head, custody))
                    self.assertEqual(store.ticket_round(REPO, 1).fix_rounds, int(outcome == "settled"
                                                                                  and store.canonical_verdict(
                                                                                      REPO, 1, SHA).verdict == "FIX"))
                    store.reconcile_verdict(base, head, comments[comment], passed)
                    self.assertEqual(self.snapshot(store), after)

    def test_only_the_reconciliation_transaction_routes_a_verdict(self):
        callers = set()
        for path in ("fleet/store/tickets.py", "fleet/store/verdicts.py"):
            tree = ast.parse((ROOT / path).read_text(encoding="utf-8"))
            for function in ast.walk(tree):
                if isinstance(function, ast.FunctionDef) and any(
                        isinstance(node, ast.Attribute) and node.attr == "_route_verdict"
                        and isinstance(node.ctx, ast.Load) for node in ast.walk(function)):
                    callers.add(function.name)
        self.assertEqual(callers, {"_reconcile_verdict"})


def expected_outcome(canonical, comment, head, custody):
    if comment == "self" or canonical != "none" and comment in ("verdict", "findings"):
        return "held"
    if canonical == "none" and comment == "none":
        return "none"
    if custody == "starting":
        return "custody"
    if canonical != "published" and comment == "none":
        return "publish"
    if head is None:
        return "wait"
    return "held" if head == NEXT else "settled"
