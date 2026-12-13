from unittest.mock import patch

from fleet.orca.prune import allocation_refusal

from .support import LoopCase, row


class BranchAllocationDecisionTest(LoopCase):
    def test_a_branch_allocation_refusal_is_logged_and_listed_once(self):
        orca = self.orcas["mac"]
        refusal = allocation_refusal({"requested": "task/a", "allocated": "task/a-2", "local": "none",
                                      "remote": "a" * 40, "request": "orca-request-7"})
        with patch.object(orca, "ensure_worktree", side_effect=refusal):
            for _ in range(3):
                self.check()
                self.jobs.wait(5)
                self.clock.now += 61
            decisions = self.check()["decisions"]
            self.jobs.wait(5)
        [decision] = [entry for entry in decisions if entry["condition"] == "branch-allocation"]
        self.assertEqual(decision["issue"], 1)
        for part in ("task/a-2", "task/a", "orca-request-7"):
            self.assertIn(part, decision["reason"])
        logged = [line for line in self.logs if "start refused" in line]
        self.assertTrue(logged)
        for part in ("requested task/a", "allocated task/a-2", "remote ref " + "a" * 40, "request orca-request-7"):
            self.assertIn(part, logged[0])

        self.open_lease(age=0)
        self.assertFalse(any(d["condition"] == "branch-allocation" for d in self.check()["decisions"]))

    def test_restart_refusal_stays_visible_until_the_coder_is_replaced(self):
        self.tracking.rows = [row(status="In Progress")]
        self.open_lease(age=16 * 60)
        refusal = allocation_refusal({"requested": "task/a", "allocated": "task/a-2", "local": "none",
                                      "remote": "a" * 40, "request": "restart-request"})
        with patch.object(self.orcas["mac"], "ensure_worktree", side_effect=refusal):
            self.check()
        [line] = [line for line in self.logs if "restart refused" in line]
        for part in ("requested task/a", "allocated task/a-2", "local ref none", "remote ref " + "a" * 40,
                     "request restart-request"):
            self.assertIn(part, line)
        [decision] = [d for d in self.check()["decisions"] if d["condition"] == "branch-allocation"]
        self.assertIn("restart-request", decision["reason"])
        self.assertEqual(self.leases()[0].restarts, 1)
        self.assertFalse(any(d["condition"] == "branch-allocation" for d in self.check()["decisions"]))
