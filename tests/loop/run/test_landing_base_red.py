from fleet.loop.decide import base_red

from .test_landing import LandingCase
from .test_rounds import run

TASK_RUN, BASE_RUN, GREEN_BASE_RUN = 102, 301, 302


class BaseRedLandingTest(LandingCase):
    def setUp(self):
        super().setUp()
        self.job_rows = {TASK_RUN: [job("checks", "failure"), job("lint", "success")],
                         BASE_RUN: [job("checks", "failure"), job("lint", "success")]}
        self.tracking.jobs = lambda repo, run_id: self.job_rows.get(int(run_id), [])

    def red_landing(self, *base_runs):
        self.approve()
        self.runs(run(self.remote_sha(), number=TASK_RUN), *base_runs)
        for _ in range(4):
            self.check()

    def base_run(self, number=BASE_RUN, conclusion="failure", created="2026-12-01T00:00:00Z"):
        return run(self.base, branch="main", number=number, conclusion=conclusion, event="push", created_at=created)

    def test_failures_already_red_on_the_base_park_the_round_without_counting(self):
        self.red_landing(self.base_run())
        ticket = self.ticket()
        self.assertEqual((ticket.state, ticket.ci_rounds), ("landing_retry", 0))
        self.assertTrue(ticket.blocked.startswith(base_red.BASE_WAIT))
        self.assertIn(self.base, ticket.blocked)
        self.assertEqual((self.coders(), self.leases()), ([], []))
        result = self.check()
        self.assertEqual((self.coders(), result["decisions"]), ([], []))

    def test_a_failure_green_on_the_base_counts_and_starts_a_coder(self):
        self.job_rows[BASE_RUN] = [job("checks", "success"), job("lint", "success")]
        self.red_landing(self.base_run(conclusion="success"))
        [coder] = self.coders()
        self.assertIn("Landing CI failed", coder["brief"])
        self.assertEqual(self.ticket().ci_rounds, 1)

    def test_a_failure_missing_on_the_base_counts(self):
        self.red_landing()
        [coder] = self.coders()
        self.assertEqual(self.ticket().ci_rounds, 1)

    def test_one_failure_green_on_the_base_counts_even_when_another_is_red_there(self):
        self.job_rows[TASK_RUN] = [job("checks", "failure"), job("lint", "failure")]
        self.red_landing(self.base_run())
        [coder] = self.coders()
        self.assertEqual(self.ticket().ci_rounds, 1)

    def test_a_parked_round_resumes_once_when_the_base_turns_green(self):
        self.red_landing(self.base_run())
        self.assertEqual(self.coders(), [])
        self.job_rows[GREEN_BASE_RUN] = [job("checks", "success"), job("lint", "success")]
        self.runs(run(self.remote_sha(), number=TASK_RUN), self.base_run(),
                  self.base_run(number=GREEN_BASE_RUN, conclusion="success", created="2026-12-02T00:00:00Z"))
        for _ in range(4):
            self.check()
        [coder] = self.coders()
        self.assertIn("Landing CI failed", coder["brief"])
        ticket = self.ticket()
        self.assertEqual((ticket.state, ticket.ci_rounds, ticket.blocked), ("coding", 0, None))
        for _ in range(3):
            self.check()
        self.assertEqual(len(self.coders()), 1)

    def test_a_parked_round_waits_while_the_base_stays_red(self):
        self.red_landing(self.base_run())
        for _ in range(3):
            self.check()
        ticket = self.ticket()
        self.assertEqual((ticket.state, ticket.ci_rounds, self.coders()), ("landing_retry", 0, []))
        self.assertTrue(ticket.blocked.startswith(base_red.BASE_WAIT))


def job(name, conclusion):
    return {"name": name, "status": "completed", "conclusion": conclusion}
