import unittest

from fleet.loop.decide.liveness import HUNG_AGE
from fleet.loop.run.harness import HUNG_PROMPT

from .support import LoopCase


def shown(clock, verdict="live", activity="working", output_ago=20):
    return {"dispatch": {"progressUpdatedAt": None},
            "projection": {"liveness": {"verdict": verdict}, "stage": {"activity": activity},
                           "resource": {"terminalState": "active"}},
            "terminal": {"connected": True, "lastOutputAt": (clock.now - output_ago) * 1000, "agentWait": None}}


class HarnessLivenessTest(LoopCase):
    def sent(self, name):
        return [fields for called, fields in self.orcas["mac"].calls if called == name]

    def test_a_live_worker_in_a_long_tool_call_keeps_its_lease_after_a_loop_reload(self):
        self.open_lease(age=40 * 60)
        self.orcas["mac"].harness["ctx_old_1"] = shown(self.clock)
        self.check()
        self.check()
        [lease] = self.leases()
        self.assertEqual((lease.session.dispatch, lease.restarts), ("ctx_old_1", 0))
        self.assertAlmostEqual(lease.updated_at, self.clock.now - 20, places=3)
        self.assertEqual(lease.harness["activity"], "working")
        self.assertEqual((self.orcas["mac"].workers, self.sent("stop_worker"), self.sent("send_text")), ([], [], []))

    def test_a_killed_worker_restarts_on_the_check_its_observation_requests(self):
        self.open_lease(age=60)
        self.orcas["mac"].harness["ctx_old_1"] = shown(self.clock, verdict="exited")
        self.check()
        self.assertEqual(self.orcas["mac"].workers, [])
        self.assertTrue(self.accounts.check_state("loop")["pending"])
        self.check()
        [lease] = self.leases()
        self.assertEqual(lease.restarts, 1)
        self.assertNotEqual(lease.session.dispatch, "ctx_old_1")
        self.assertIn({"dispatch": "ctx_old_1", "terminal": "term_old_1"}, self.sent("stop_worker"))

    def test_a_hung_tool_call_is_interrupted_and_prompted_not_restarted(self):
        self.open_lease(age=40 * 60)
        self.orcas["mac"].harness["ctx_old_1"] = shown(self.clock, output_ago=HUNG_AGE + 60)
        self.check()
        self.assertEqual((self.orcas["mac"].workers, self.sent("interrupt")), ([], []))
        self.check()
        self.assertEqual(self.sent("interrupt"), [{"terminal": "term_old_1"}])
        self.assertEqual(self.sent("send_text"), [{"terminal": "term_old_1", "text": HUNG_PROMPT}])
        [lease] = self.leases()
        self.assertEqual((lease.session.dispatch, lease.restarts, lease.harness["hangs"]), ("ctx_old_1", 0, 1))
        self.check()
        self.assertEqual(len(self.sent("interrupt")), 1)
        self.assertEqual(self.orcas["mac"].workers, [])

    def test_an_unobservable_worker_falls_back_to_lease_age(self):
        self.open_lease(age=16 * 60)
        self.check()
        [lease] = self.leases()
        self.assertEqual(lease.restarts, 1)
        self.assertIsNone(lease.harness)


if __name__ == "__main__":
    unittest.main()
