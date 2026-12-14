from tests.tracking.supervise import test_supervise as support


def pull_run(number, workflow, conclusion, pull=7, base="staging", sha="a" * 40, **fields):
    created = f"2026-02-0{number % 9 + 1}T00:00:00Z"
    return support.run(number, f"feature-{pull}", conclusion, created, event="pull_request",
                       path=f".github/workflows/{workflow}", head_sha=sha,
                       pull_requests=[{"number": pull, "base": {"ref": base}, "head": {"ref": f"feature-{pull}"}}],
                       ) | fields


class ReleasePullWakeTest(support.ReleaseWakeTest):
    def setUp(self):
        super().setUp()
        self.supervisor.projects = [support.PROJECTS[0] | {"release_workflow": ["staging.yml", "codeql.yml"]}]

    def test_one_wake_per_pull_request_and_attempt(self):
        self.poller.runs = {1: pull_run(1, "codeql.yml", "failure")}
        self.tick()
        self.poller.runs[2] = pull_run(2, "staging.yml", "failure")
        self.tick()
        self.assertEqual(len(self.wakes()), 1)
        self.assertIn("pull request #7 into staging", self.wakes()[0])
        self.assertIn("https://ci/1", self.wakes()[0])
        self.poller.runs[1] = pull_run(1, "codeql.yml", "failure", run_attempt=2)
        self.tick()
        self.tick()
        self.assertEqual(len(self.wakes()), 2)
        self.poller.runs[3] = pull_run(3, "codeql.yml", "timed_out", sha="b" * 40)
        self.tick()
        self.poller.runs[4] = pull_run(4, "staging.yml", "failure", pull=8, base="main")
        self.tick()
        self.assertEqual(len(self.wakes()), 4)
        self.assertIn("pull request #8 into main", self.wakes()[3])

    def test_ignores_other_workflows_bases_and_runs_that_are_not_red(self):
        self.poller.runs = {
            1: pull_run(1, "ci.yml", "failure"),
            2: pull_run(2, "codeql.yml", "failure", base="development"),
            3: pull_run(3, "codeql.yml", "cancelled"),
            4: pull_run(4, "staging.yml", None, status="in_progress"),
            5: pull_run(5, "staging.yml", "success"),
        }
        self.tick()
        self.assertEqual(self.wakes(), [])

    def test_a_newer_green_run_of_the_same_workflow_clears_the_pull_request(self):
        self.poller.runs = {1: pull_run(1, "codeql.yml", "failure"), 2: pull_run(2, "codeql.yml", "success")}
        self.tick()
        self.assertEqual(self.wakes(), [])

    def test_one_named_workflow_ignores_pull_request_runs(self):
        self.poller.runs = {1: pull_run(1, "codeql.yml", "failure")}
        for setting in ("codeql.yml", ["codeql.yml"]):
            with self.subTest(setting=setting):
                self.supervisor.projects = [support.PROJECTS[0] | {"release_workflow": setting}]
                self.tick()
                self.assertEqual(self.wakes(), [])

    def test_only_historical_pull_wakes_are_capped(self):
        workflows = ["staging.yml", "codeql.yml", "production.yml"]
        self.supervisor.projects = [support.PROJECTS[0] | {"release_workflow": workflows}]
        self.poller.runs = {n: pull_run(n, workflows[n % 3], "failure", pull=n) for n in range(1, 202)}
        self.tick()
        self.assertEqual(len(self.wakes()), 201)
        self.tick()
        self.tick()
        self.assertEqual(len(self.wakes()), 201)
        self.poller.runs.clear()
        self.tick()
        self.assertEqual(len(self.accounts.check_state("release_ci")["result"]["pull_woken"]), 200)
