from functools import partial
from types import SimpleNamespace
from unittest.mock import patch

from fleet.loop.decide.landing_mode import pinned_checks
from fleet.loop.run import landing_cycle, landing_switch
from fleet.store import LeaseSession

from .support import REPO, ROUTE
from .test_landing_cycle import LandingCycleCase
from .test_rounds import run
from .test_verdict_settlement import trusted

SECOND = "task/extra-2"


def verdict(sha):
    return trusted(f"REVIEW VERDICT: PUSH {sha}\nTier: normal\n\nReady.", url=f"https://github.test/c/{sha[:7]}")


class PausedHandbackTest(LandingCycleCase):
    def review_push(self):
        pass

    def hand_back(self):
        self.loop.paused = True
        self.drain()
        head = self.cutover_head()
        self.row["body"] = self.row["body"].replace("Kind: ui", "Kind: backend")
        second = self.remote_sha(SECOND)
        other = self.tracking.rows[1]
        other["body"] = other["body"].replace("Kind: ui", "Kind: backend")
        with self.store._connection as db:
            db.execute("DELETE FROM tickets WHERE issue = 2")
        session = LeaseSession("ctx-2", "term-2", "mac", "acct-mac", ROUTE, "normal")
        self.store.open_lease(2, "coder", repository=REPO, stage="Coding", session=session)
        self.store.complete_round(REPO, 2, dispatch="ctx-2", terminal="term-2", branch=SECOND,
                                  worktree=str(self.worktree), pushed=second)
        self.push(head)
        self.assertEqual({issue: state.state for issue, state in self.store.ticket_rounds(REPO).items()},
                         {1: "ci_pending", 2: "ci_pending"})
        self.assertEqual(self.leases(), [])
        return head, second

    def review(self, head, second):
        self.row["comments"] = [verdict(head)]
        self.tracking.rows[1]["comments"] = [verdict(second)]

    def checking(self, times=12):
        for _ in range(times):
            self.check()
            batch = self.store.landing_batch()
            if batch and batch["stage"] == "checking":
                return batch
        return batch

    def test_reviewed_first_handbacks_land_in_one_pinned_batch_while_paused(self):
        head, second = self.hand_back()
        self.review(head, second)
        starts = len(self.starts())
        record = self.switch("batch", head=head, cutover=1, others=[2])
        self.assertEqual(record["phase"], "cutover")
        self.assertEqual(record["cutover"]["heads"], [[1, head], [2, second]])
        self.assertEqual(self.switch("batch", head=head, cutover=1, others=[2]), record)
        batch = self.checking()
        self.assertEqual((batch["stage"], sorted(self.issues(batch))), ("checking", [1, 2]))
        self.assertEqual(self.mode()["cutover"]["generation"], batch["generation"])
        self.assertEqual(self.switch("batch", head=head, cutover=1, others=[2])["revision"], self.mode()["revision"])
        self.assertEqual((self.leases(), len(self.starts()), self.merges), ([], starts, []))
        self.green()
        for _ in range(8):
            self.check()
        self.assertIsNone(self.store.landing_batch())
        self.assertEqual((self.merges, len(self.starts())), ([40], starts))

    def test_rollback_waits_for_pinned_ci_and_invalidates_queued_checks(self):
        head, second = self.hand_back()
        self.review(head, second)
        self.switch("batch", head=head, cutover=1, others=[2])
        states = self.store.ticket_rounds(REPO)
        tickets = {issue: SimpleNamespace(issue=issue, open=True, labels=(), type="Task", agent_state=None)
                   for issue in states}
        commit_runs = self.loop.tracking.commit_runs

        def read_during_rollback(repo, sha):
            # Try the real drain without waiting on the suspended check in this thread.
            lock = partial(landing_cycle.landing_lock, blocking=False)
            with patch.object(landing_switch, "landing_lock", lock), self.assertRaises(BlockingIOError):
                self.drain()
            return commit_runs(repo, sha)

        with patch.object(self.loop.tracking, "commit_runs", side_effect=read_during_rollback) as read:
            landing_cycle.check_pinned(self.loop, self.project, states[1], tickets)
            read.assert_any_call(REPO, head)
        self.assertEqual(self.ticket().state, "push")
        self.drain()
        self.assertEqual(self.switch("serial")["mode"], "serial")
        before = self.store.ticket_rounds(REPO)
        self.assertEqual(before[2].state, "ci_pending")
        landing_cycle.check_pinned(self.loop, self.project, states[2], tickets)
        self.assertEqual(self.store.ticket_rounds(REPO), before)

    def test_a_member_without_an_independent_verdict_admits_no_partial_batch(self):
        head, second = self.hand_back()
        self.row["comments"] = [verdict(head)]
        starts = len(self.starts())
        self.switch("batch", head=head, cutover=1, others=[2])
        self.assertIsNone(self.checking(6))
        rounds = self.store.ticket_rounds(REPO)
        self.assertEqual((rounds[1].state, rounds[2].state), ("push", "ci_green"))
        self.assertEqual((self.leases(), len(self.starts()), self.merges), ([], starts, []))

    def test_red_task_ci_on_a_pinned_head_admits_no_batch(self):
        head, second = self.hand_back()
        self.review(head, second)
        self.tracking.workflow_runs["112"] = run(second, SECOND, "failure", 112, event="push")
        starts = len(self.starts())
        self.switch("batch", head=head, cutover=1, others=[2])
        self.assertIsNone(self.checking(6))
        self.assertEqual(self.store.ticket_rounds(REPO)[2].state, "ci_failed")
        self.assertEqual((self.leases(), len(self.starts()), self.merges), ([], starts, []))

    def test_a_missing_member_or_another_head_pins_nothing(self):
        head, second = self.hand_back()
        with self.assertRaisesRegex(RuntimeError, "#3"):
            self.switch("batch", head=head, cutover=1, others=[2, 3])
        with self.assertRaisesRegex(RuntimeError, "reviewed head"):
            self.switch("batch", head=second, cutover=1, others=[2])
        self.assertEqual(self.mode()["phase"], "draining")


class PinnedChecksTest(LandingCycleCase):
    def test_only_named_handed_back_heads_of_open_tickets_are_checked(self):
        states = self.store.ticket_rounds(REPO)
        tickets = {issue: SimpleNamespace(issue=issue, open=True, labels=(), type="Task", agent_state=None) for issue in states}
        head = states[1].head_sha
        mode = {"phase": "cutover", "cutover": {"head": head, "heads": [[1, head]], "generation": None}}
        for state, expected in (("ci_pending", [1]), ("ci_green", [1]), ("push", []), ("ci_failed", []),
                                ("reviewing", [])):
            with self.subTest(state=state):
                with self.store._connection as db:
                    db.execute("UPDATE tickets SET state = ?", (state,))
                found = pinned_checks(mode, self.store.ticket_rounds(REPO), tickets)
                self.assertEqual([row.issue for row in found], expected)
        for other in ({"phase": "draining", "cutover": None}, {"phase": "steady", "cutover": None},
                      mode | {"cutover": mode["cutover"] | {"generation": 1}},
                      mode | {"cutover": mode["cutover"] | {"heads": [[1, self.base]]}}):
            with self.subTest(mode=other):
                self.assertEqual(pinned_checks(other, self.store.ticket_rounds(REPO), tickets), [])
        self.assertEqual(pinned_checks(mode, self.store.ticket_rounds(REPO), {}), [])
