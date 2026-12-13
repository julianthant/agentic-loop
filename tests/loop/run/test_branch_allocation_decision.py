from unittest.mock import patch

from fleet.orca.adapter import allocation_refusal

from .support import LoopCase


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
