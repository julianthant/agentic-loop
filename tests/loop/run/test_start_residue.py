from unittest.mock import patch

from fleet.loop.run.custody import worker_start_key
from fleet.orca import OrcaError
from fleet.store import open_project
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

    def test_a_refused_start_keeps_an_existing_worktree(self):
        orca = self.orcas["mac"]
        orca.worktrees["task/a"] = "/existing"
        orca.fail_next("start_worker")
        self.check()
        self.assertEqual(orca.worktrees, {"task/a": "/existing"})

    def test_a_refused_start_is_logged_with_its_reason_and_never_as_started(self):
        orca = self.orcas["mac"]
        failure = OrcaError("Orca allocated a different branch for task/a")
        failure.refused = True
        with patch.object(orca, "start_worker", side_effect=failure):
            result = self.check()
        [start] = [action for action in result["actions"] if action["kind"] == "start"]
        self.assertTrue(start["state"].startswith("failed: "))
        self.assertNotIn("started", start["state"])
        self.assertTrue(any("start refused: Orca allocated a different branch" in line for line in self.logs))
