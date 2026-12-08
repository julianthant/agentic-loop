import unittest
from dataclasses import replace
from types import SimpleNamespace

from fleet.loop.decide import Action, decide
from fleet.loop.decide.liveness import exited_after_handoff
from fleet.store.activity import HARNESS_FRESH
from tests.loop.decide.test_decide import MINUTE, NOW, lease, ticket


def observed(liveness="live", activity="working", output_ago=30, terminal_state="active", seen_ago=10, **extra):
    return {"liveness": liveness, "activity": activity, "terminal_state": terminal_state,
            "output_at": None if output_ago is None else NOW - output_ago,
            "observed_at": NOW - seen_ago, **extra}


def turn(ago, *, phase="generating", till=None, **extra):
    return {"phase": phase, "at": NOW - ago, "tools": {"call": NOW + till} if till is not None else {}, **extra}


def leased(age, harness, **fields):
    return replace(lease(age=age, **fields), harness=harness)


class LivenessDecisionTest(unittest.TestCase):
    def actions(self, *leases):
        return decide([ticket(card="In progress")], list(leases), NOW)

    def test_orca_activity_cannot_keep_a_silent_worker_fresh(self):
        self.assertEqual(self.actions(leased(40 * MINUTE, observed())),
                         [Action("prompt", 1, "coder", 0, "normal")])

    def test_a_live_worker_in_a_long_tool_call_is_never_restarted_for_lease_age(self):
        self.assertEqual(self.actions(leased(40 * MINUTE, observed(output_ago=None, turn=turn(40 * MINUTE, till=1)))), [])

    def test_a_dead_worker_restarts_at_once_even_with_an_active_tool(self):
        for evidence in (observed(liveness="exited"), observed(terminal_state="released")):
            with self.subTest(evidence=evidence):
                evidence["turn"] = turn(MINUTE, till=30 * MINUTE)
                self.assertEqual(self.actions(leased(MINUTE, evidence)), [Action("restart", 1, "coder", 1, "normal")])

    def test_a_tool_call_is_interrupted_once_at_its_deadline_despite_output(self):
        call = turn(40 * MINUTE, till=0)
        self.assertEqual(self.actions(leased(40 * MINUTE, observed(output_ago=1, turn=call))),
                         [Action("interrupt", 1, "coder", 0, "normal")])
        call["interrupted_at"] = NOW - 30 * MINUTE
        self.assertEqual(self.actions(leased(40 * MINUTE, observed(turn=call))), [])

    def test_generation_stays_fresh_until_the_cap(self):
        live = observed(output_ago=None, turn=turn(10 * MINUTE))
        self.assertEqual(self.actions(leased(10 * MINUTE, live)), [])
        silent = observed(output_ago=16 * MINUTE, turn=turn(16 * MINUTE))
        self.assertEqual(self.actions(leased(16 * MINUTE, silent)), [Action("prompt", 1, "coder", 0, "normal")])

    def test_output_extends_only_existing_generation(self):
        active = observed(output_ago=60, turn=turn(16 * MINUTE))
        self.assertEqual(self.actions(leased(16 * MINUTE, active)), [])
        stale = observed(output_ago=60, seen_ago=HARNESS_FRESH + 1, turn=turn(16 * MINUTE))
        self.assertEqual(self.actions(leased(16 * MINUTE, stale)), [Action("prompt", 1, "coder", 0, "normal")])

    def test_a_worker_that_just_ended_its_turn_is_prompted_once(self):
        idle = observed(turn=turn(1, phase="idle"))
        self.assertEqual(self.actions(leased(1, idle)), [Action("prompt", 1, "coder", 0, "normal")])
        self.assertEqual(self.actions(leased(40 * MINUTE, idle, prompted=True)), [])

    def test_a_recent_idle_coder_keeps_its_files_until_death(self):
        tickets = [ticket(1, card="In progress", ceiling_files={"shared.py"}),
                   ticket(2, ceiling_files={"shared.py"})]
        idle = leased(1, observed(turn=turn(1, phase="idle")), prompted=True)
        self.assertEqual(decide(tickets, [idle], NOW), [])
        dead = replace(idle, harness={**idle.harness, "liveness": "exited"})
        self.assertEqual(decide(tickets, [dead], NOW),
                         [Action("restart", 1, "coder", 1, "normal"), Action("start", 2, "coder", 0, "normal")])

    def test_without_hook_or_a_fresh_observation_the_lease_age_rules_apply(self):
        stale = observed(liveness="exited", seen_ago=HARNESS_FRESH + 1)
        self.assertEqual(self.actions(leased(5 * MINUTE, stale)), [])
        self.assertEqual(self.actions(leased(16 * MINUTE, None)), [Action("restart", 1, "coder", 1, "normal")])

    def test_a_managed_lease_with_a_missing_observation_is_prompted_without_age_restart(self):
        harness = {"managed": True}
        self.assertEqual(self.actions(leased(16 * MINUTE, harness)), [Action("prompt", 1, "coder", 0, "normal")])
        self.assertEqual(self.actions(leased(16 * MINUTE, harness, prompted=True)), [])

    def test_only_a_confirmed_exit_after_the_round_left_coding_ends_the_coder_lease(self):
        gone = leased(MINUTE, {"confirmed_exit": True})
        for state, ended in (("ci_pending", True), ("ci_green", True), ("reviewing", True), ("coding", False)):
            self.assertIs(exited_after_handoff(gone, SimpleNamespace(state=state)), ended, state)
        self.assertFalse(exited_after_handoff(gone, None))
        self.assertFalse(exited_after_handoff(leased(MINUTE, observed()), SimpleNamespace(state="ci_pending")))
        self.assertFalse(exited_after_handoff(replace(gone, role="reviewer"), SimpleNamespace(state="reviewing")))


if __name__ == "__main__":
    unittest.main()
