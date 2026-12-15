from .test_rounds import BRANCH, RoundCase, run


class RoundWorktreeDriftTest(RoundCase):
    def test_restarting_a_round_on_a_drifted_checkout_launches_nothing_until_it_recovers(self):
        self.push()
        self.runs(run())
        self.check()
        self.check()
        orca = self.orcas["mac"]
        ensured = sum(verb == "ensure_worktree" for verb, _ in orca.calls)
        orca.checkouts[str(self.worktree)] = "feasibility/startup"
        orca.workers[0]["state"] = "stopped"
        for delay in (0, 61, 121):
            self.clock.now += delay
            self.check()
        self.assertEqual(len(self.starts()), 1)
        self.assertEqual(sum(verb == "ensure_worktree" for verb, _ in orca.calls), ensured)
        [flag] = [flag for flag in self.loop.check()["decisions"] if flag.get("kind") == "worktree_drift"]
        self.assertEqual((flag["issue"], flag["branch"]), (1, BRANCH))
        for named in ("feasibility/startup", str(self.worktree)):
            self.assertIn(named, flag["reason"])
        del orca.checkouts[str(self.worktree)]
        for delay in (241, 0, 0):
            self.clock.now += delay
            self.check()
        self.assertEqual(len(self.starts()), 2)
        self.assertEqual([flag for flag in self.loop.check()["decisions"] if flag.get("kind") == "worktree_drift"], [])
