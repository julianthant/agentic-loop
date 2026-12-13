from threading import Event
from unittest.mock import patch

from fleet.loop.run.custody import worker_start_key
from fleet.orca import OrcaError
from fleet.orca.prune import WorktreeDrift
from fleet.store import DecisionsStore, open_project
from fleet.store.accounts import AccountKey, UsageReading

from .support import LoopCase


class StartResidueTest(LoopCase):
    def test_three_checks_waiting_at_seat_admission_create_no_worktree(self):
        orca = self.orcas["mac"]
        with patch.object(self.accounts, "admit", return_value=(None, "no free sessions")) as admit:
            for delay in (0, 61, 121):
                self.clock.now += delay
                self.accounts.record_pass({AccountKey("mac", "codex", "acct-mac"): UsageReading(self.clock.now, ())},
                                          now=self.clock.now)
                self.check()
        self.assertEqual(admit.call_count, 3)
        self.assertEqual(orca.worktrees, {})
        self.assertFalse(any(name == "ensure_worktree" for name, _ in orca.calls))
        self.assertEqual(self.leases(), [])

    def test_a_refused_start_removes_the_worktree_it_created(self):
        orca = self.orcas["mac"]
        failure = OrcaError("worker-start refused")
        failure.refused = True
        launches = []

        def refuse(*, before_start, request, **fields):
            before_start()
            with open_project(self.project.database) as store:
                owned = {entry.kind: entry.identity for entry in store.owned(1)}
            launches.append((dict(orca.worktrees), self.accounts.check_state(worker_start_key(request))["result"], owned))
            raise failure

        with patch.object(orca, "start_worker", refuse):
            self.check()
        [(worktrees, intent, owned)] = launches
        self.assertIn("task/a", worktrees)
        self.assertEqual(owned, {"worktree": worktrees["task/a"], "local_branch": "task/a"})
        with open_project(self.project.database) as store:
            self.assertEqual([(entry.kind, entry.identity) for entry in store.owned(1)], [("local_branch", "task/a")])
        self.assertIs(intent["prepare_base"], False)
        self.assertEqual(orca.worktrees, {})
        self.assertEqual(self.leases(), [])
        self.assertIsNone(self.tracking.rows[0]["card"]["agent"])

    def test_a_drifted_ticket_worktree_holds_retries_with_one_decision_naming_both_branches(self):
        orca = self.orcas["mac"]
        drift = WorktreeDrift(1, "task/a", ("feasibility/startup",), ("/wt/a",))
        with patch.object(orca, "ensure_worktree", side_effect=drift) as ensure:
            for delay in (0, 61, 121):
                self.clock.now += delay
                self.check()
        self.assertEqual(ensure.call_count, 3)
        self.assertEqual(orca.worktrees, {})
        self.assertEqual(self.leases(), [])
        [decision] = DecisionsStore(self.accounts.path).list_decisions()
        self.assertEqual((decision.kind, decision.sender), ("worktree", "example-org/example-app"))
        self.assertIn("#1", decision.subject)
        for branch in ("task/a", "feasibility/startup", "/wt/a"):
            self.assertIn(branch, decision.body)

    def test_a_refused_start_keeps_an_existing_worktree(self):
        orca = self.orcas["mac"]
        orca.worktrees["task/a"] = "/existing"
        orca.fail_next("start_worker")
        self.check()
        self.assertEqual(orca.worktrees, {"task/a": "/existing"})

    def test_a_refused_start_reports_starting_then_failed_with_its_reason_and_never_started(self):
        orca = self.orcas["mac"]
        failure = OrcaError("Orca allocated a different branch for task/a")
        failure.refused = True
        entered, release = Event(), Event()

        def refuse(**fields):
            entered.set()
            if not release.wait(10):
                raise AssertionError("the start was never released")
            raise failure

        with patch.object(orca, "start_worker", refuse):
            [first] = [action for action in self.loop.check()["actions"] if action["kind"] == "start"]
            self.assertTrue(entered.wait(5))
            self.assertEqual(first["state"], "starting")
            release.set()
            self.jobs.wait(5)
            later = [action["state"] for action in self.loop.check()["actions"] if action["kind"] == "start"]
        self.assertEqual(later, ["failed: OrcaError: Orca allocated a different branch for task/a", "waiting"])
        self.assertTrue(any("start refused: Orca allocated a different branch" in line for line in self.logs))
