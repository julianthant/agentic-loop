import unittest

from fleet.loop.run import project_check, step_actions, step_failures, step_leases, step_rounds


def check():
    return project_check.ProjectCheck(None, None, [], [], [], [], set(), {}, {}, 0, {})


class ProjectCheckTest(unittest.TestCase):
    def test_steps_run_in_order_and_return_records_idle_and_flags(self):
        seen = []

        def first(state):
            seen.append("first")
            state.records.append("record")
            state.idle.append("idle")
            state.flags.append("flag")

        def second(state):
            seen.append("second")

        self.assertEqual(project_check.run(check(), (first, second)), (["record", "idle"], ["flag"]))
        self.assertEqual(seen, ["first", "second"])

    def test_a_stopping_step_ends_the_check(self):
        seen = []

        def stop(state):
            seen.append("stop")
            state.flags.append("flag")
            state.stopped = True

        self.assertEqual(project_check.run(check(), (stop, lambda state: seen.append("later"))), ([], ["flag"]))
        self.assertEqual(seen, ["stop"])

    def test_screens_follow_what_they_filter(self):
        steps = list(project_check.STEPS)
        order = [step_rounds.read_tickets, step_rounds.read_rounds, step_rounds.plan_rounds,
                 step_rounds.screen_parked_waits, step_rounds.collect_round_flags, step_rounds.hold_unprovable_starts,
                 step_failures.screen_failures, step_failures.stop_when_paused, step_leases.maintain_parking,
                 step_leases.run_wait_clock, step_leases.tend_leases, step_actions.dispatch_planned,
                 step_actions.settle_verdicts]
        self.assertEqual([step for step in steps if step in order], order)


if __name__ == "__main__":
    unittest.main()
