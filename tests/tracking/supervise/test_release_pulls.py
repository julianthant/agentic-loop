from fleet.tracking.poller import Poller
from tests.tracking.poller.test_poller import FakeGitHub
from tests.tracking.supervise import test_supervise as support


def open_pull(base="staging", sha="a" * 40):
    return {"state": "open", "base": {"ref": base}, "head": {"sha": sha}}


def pull_run(number, workflow, conclusion, pull=7, base="staging", sha="a" * 40, **fields):
    created = f"2026-02-0{number % 9 + 1}T00:00:00Z"
    return support.run(number, f"feature-{pull}", conclusion, created, event="pull_request",
                       path=f".github/workflows/{workflow}", head_sha=sha,
                       pull_requests=[{"number": pull, "base": {"ref": base}, "head": {"ref": f"feature-{pull}"}}],
                       ) | fields


class ReleasePullWakeTest(support.ReleaseWakeTest):
    def setUp(self):
        super().setUp()
        self.poller.pulls = {7: open_pull(), 8: open_pull("main")}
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
        self.poller.pulls[7] = open_pull(sha="b" * 40)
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
        self.poller.pulls = {n: open_pull() for n in range(1, 202)}
        self.poller.runs = {n: pull_run(n, workflows[n % 3], "failure", pull=n) for n in range(1, 202)}
        self.tick()
        self.assertEqual(len(self.wakes()), 201)
        self.tick()
        self.tick()
        self.assertEqual(len(self.wakes()), 201)
        self.poller.pulls.clear()
        self.tick()
        self.assertEqual(len(self.accounts.check_state("release_ci")["result"]["pull_woken"]), 200)

    def test_closed_retargeted_and_superseded_pulls_in_recent_runs_do_not_wake(self):
        self.poller.runs = {1: pull_run(1, "codeql.yml", "failure")}
        for pull in (open_pull() | {"state": "closed"}, open_pull("development"), open_pull(sha="b" * 40)):
            self.poller.pulls[7] = pull
            self.tick()
            self.assertEqual(self.wakes(), [])
        self.poller.pulls[7] = open_pull()
        self.tick()
        self.assertEqual(len(self.wakes()), 1)
        self.poller.pulls[7]["state"] = "closed"
        self.tick()
        self.assertEqual(self.accounts.check_state("release_ci")["result"]["pulls"], [])
        self.assertEqual(len(self.wakes()), 1)

    def test_open_release_failure_outside_the_recent_page_wakes_once(self):
        project = self.supervisor.projects[0] | {"board": 2}
        github = FakeGitHub()
        root = f"/repos/{project['repository']}"
        github.serve(root + "/pulls?per_page=100&page=1&state=open&sort=created&direction=asc",
                     [open_pull() | {"number": 7}], '"open"')
        recent = [pull_run(n, "codeql.yml", "failure", pull=n, base="development", sha="c" * 40)
                  for n in range(1, 101)]
        github.serve(root + "/actions/runs?per_page=100&page=1", {"workflow_runs": recent}, '"recent"')
        endpoint = root + "/actions/workflows/codeql.yml/runs?per_page=100&page=1&event=pull_request&head_sha="
        github.serve(endpoint + "a" * 40, {"workflow_runs": [pull_run(101, "codeql.yml", "failure")]}, '"head"')
        self.supervisor.poller = Poller([project], github, clock=self.clock)
        self.supervisor.poller.poll()
        self.tick()
        self.tick()
        self.assertEqual(len(self.wakes()), 1)
        self.assertIn("https://ci/101", self.wakes()[0])

    def test_unavailable_pull_data_does_not_block_branch_alerts_or_repeat_wakes(self):
        self.poller.runs = {1: pull_run(1, "codeql.yml", "failure")}
        self.tick()
        self.poller.runs[2] = support.run(2, "main", "failure", "2026-02-02T00:00:00Z")
        self.poller.runs[3] = pull_run(3, "codeql.yml", "failure", pull=8, base="main")
        self.poller.pulls_stale = True
        self.tick()
        self.assertEqual(len(self.wakes()), 2)
        self.assertIn("Red main CI", self.wakes()[1])
        self.assertEqual(len(self.accounts.check_state("release_ci")["result"]["pulls"]), 1)
        self.poller.pulls_stale = False
        self.tick()
        self.assertEqual(len(self.wakes()), 3)
        self.assertIn("pull request #8", self.wakes()[2])
