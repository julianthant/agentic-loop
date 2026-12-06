import unittest
from dataclasses import replace

from fleet.loop.decide import Action, decide
from fleet.loop.decide.liveness import HARNESS_FRESH, HUNG_AGE, fresh_at, harness_state
from tests.loop.decide.test_decide import MINUTE, NOW, lease, ticket


def observed(liveness="live", activity="working", output_ago=30, progress_ago=None, waiting=False,
             terminal_state="active", seen_ago=10, **extra):
    return {"liveness": liveness, "activity": activity, "terminal_state": terminal_state, "connected": True,
            "output_at": None if output_ago is None else NOW - output_ago,
            "progress_at": None if progress_ago is None else NOW - progress_ago,
            "waiting": waiting, "observed_at": NOW - seen_ago, **extra}


def leased(age, harness, **fields):
    return replace(lease(age=age, **fields), harness=harness)


class HarnessStateTest(unittest.TestCase):
    def test_classifies_each_observation(self):
        cases = {
            "no observation": (None, None),
            "stale observation": (observed(seen_ago=HARNESS_FRESH + 1), None),
            "exited": (observed(liveness="exited"), "dead"),
            "terminal released": (observed(terminal_state="released"), "dead"),
            "unknown liveness": (observed(liveness="unknown"), None),
            "working with recent output": (observed(output_ago=30), "working"),
            "working with recent progress only": (observed(output_ago=None, progress_ago=60), "working"),
            "working with no output past the hung window": (observed(output_ago=HUNG_AGE + 1), "hung"),
            "working with no timestamps": (observed(output_ago=None), None),
            "idle at its prompt": (observed(activity="idle", output_ago=HUNG_AGE * 3), "idle"),
            "waiting on a human": (observed(waiting=True), "waiting"),
        }
        for name, (harness, expected) in cases.items():
            with self.subTest(name):
                self.assertEqual(harness_state(harness, NOW), expected)

    def test_fresh_at_is_the_newest_working_evidence_and_never_the_future(self):
        self.assertEqual(fresh_at(observed(output_ago=30, progress_ago=90), NOW), NOW - 30)
        self.assertEqual(fresh_at(observed(output_ago=-50), NOW), NOW)
        self.assertEqual(fresh_at(observed(activity="idle", output_ago=5, progress_ago=200), NOW), NOW - 200)
        self.assertIsNone(fresh_at(observed(activity="idle", output_ago=5), NOW))
        self.assertIsNone(fresh_at(observed(output_ago=HUNG_AGE + 1), NOW))
        self.assertIsNone(fresh_at(observed(liveness="exited", progress_ago=5), NOW))
        self.assertEqual(fresh_at(observed(waiting=True, output_ago=None), NOW), NOW)


class LivenessDecisionTest(unittest.TestCase):
    def actions(self, *leases):
        return decide([ticket(card="In progress")], list(leases), NOW)

    def test_orca_activity_cannot_keep_a_silent_worker_fresh(self):
        self.assertEqual(self.actions(leased(40 * MINUTE, observed())),
                         [Action("prompt", 1, "coder", 0, "normal")])

    def test_a_live_worker_in_a_long_tool_call_is_never_restarted_for_lease_age(self):
        self.assertEqual(self.actions(leased(40 * MINUTE, observed(output_ago=20))), [])

    def test_a_dead_worker_restarts_at_once(self):
        self.assertEqual(self.actions(leased(1 * MINUTE, observed(liveness="exited"))),
                         [Action("restart", 1, "coder", 1, "normal")])

    def test_a_hung_tool_call_is_interrupted_not_restarted(self):
        self.assertEqual(self.actions(leased(40 * MINUTE, observed(output_ago=HUNG_AGE + 1))),
                         [Action("interrupt", 1, "coder", 0, "normal")])

    def test_an_interrupted_call_waits_one_hung_window_before_the_next_interrupt(self):
        recent = observed(output_ago=HUNG_AGE + 1, hangs=1, interrupted_at=NOW - 60)
        self.assertEqual(self.actions(leased(40 * MINUTE, recent)), [])
        again = observed(output_ago=HUNG_AGE + 1, hangs=1, interrupted_at=NOW - HUNG_AGE)
        self.assertEqual(self.actions(leased(40 * MINUTE, again)), [Action("interrupt", 1, "coder", 0, "normal")])

    def test_a_third_hang_in_a_row_restarts_as_stuck(self):
        stuck = observed(output_ago=HUNG_AGE + 1, hangs=2, interrupted_at=NOW - HUNG_AGE)
        self.assertEqual(self.actions(leased(40 * MINUTE, stuck)), [Action("restart", 1, "coder", 1, "normal")])

    def test_progress_after_an_interrupt_breaks_the_hang_streak(self):
        recovered = observed(output_ago=HUNG_AGE + 1, progress_ago=HUNG_AGE + 1, hangs=2,
                             interrupted_at=NOW - 2 * HUNG_AGE)
        self.assertEqual(self.actions(leased(40 * MINUTE, recovered)), [Action("interrupt", 1, "coder", 0, "normal")])

    def test_an_idle_worker_is_prompted_then_restarted_by_lease_age(self):
        idle = observed(activity="idle", output_ago=HUNG_AGE * 3)
        self.assertEqual(self.actions(leased(5 * MINUTE, idle)), [])
        self.assertEqual(self.actions(leased(11 * MINUTE, idle)), [Action("prompt", 1, "coder", 0, "normal")])
        self.assertEqual(self.actions(leased(16 * MINUTE, idle, prompted=True)),
                         [Action("restart", 1, "coder", 1, "normal")])

    def test_a_worker_waiting_on_a_human_is_left_alone(self):
        self.assertEqual(self.actions(leased(40 * MINUTE, observed(waiting=True))), [])

    def test_without_a_fresh_observation_the_lease_age_rules_apply(self):
        stale = observed(liveness="exited", seen_ago=HARNESS_FRESH + 1)
        self.assertEqual(self.actions(leased(5 * MINUTE, stale)), [])
        self.assertEqual(self.actions(leased(16 * MINUTE, None)), [Action("restart", 1, "coder", 1, "normal")])


if __name__ == "__main__":
    unittest.main()
