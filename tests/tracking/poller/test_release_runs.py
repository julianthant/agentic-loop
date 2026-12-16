import unittest
from urllib.parse import urlencode

from fleet.tracking.poller import Poller
from tests.tracking.poller import test_poller as support


class ReleaseRunsTest(unittest.TestCase):
    def setUp(self):
        self.github = support.FakeGitHub()
        self.root = "/repos/sample/first/actions/workflows"

    def runs(self, release_workflow):
        project = support.PROJECT | {"release_workflow": release_workflow, "staging_branch": "staging",
                                     "production_branch": "main"}
        poller = Poller([project], self.github, clock=support.Clock())
        poller.poll()
        return poller.snapshot(project["repository"])["runs"]["data"]

    def workflow_paths(self):
        return sorted(path for path, _ in self.github.rest_calls if path.startswith(self.root))

    def serve_pulls(self, rows):
        self.github.serve("/repos/sample/first/pulls?per_page=100&page=1&state=open&sort=created&direction=asc",
                          rows, '"open"')

    def test_each_named_workflow_is_read_by_release_branch_and_pull_request_base(self):
        def pull(number, base):
            return {"number": number, "state": "open", "base": {"ref": base},
                    "head": {"ref": f"feature-{number}", "sha": "a" * 40}}

        self.serve_pulls([pull(1, "staging"), pull(2, "main"), pull(3, "development")])
        pulls = {"workflow_runs": [
            {"id": 11, "event": "pull_request", "head_branch": "feature-1", "pull_requests": [pull(1, "staging")]},
            {"id": 12, "event": "pull_request", "head_branch": "feature-2", "pull_requests": [pull(2, "main")]},
            {"id": 13, "event": "pull_request", "head_branch": "feature-3", "pull_requests": [pull(3, "development")]},
            {"id": 14, "event": "pull_request", "head_branch": "feature-4", "pull_requests": []},
        ]}
        for run in pulls["workflow_runs"]:
            run["head_sha"] = "a" * 40
        query = urlencode({"per_page": 100, "page": 1, "event": "pull_request", "head_sha": "a" * 40})
        self.github.serve(f"{self.root}/codeql.yml/runs?{query}", pulls, '"pulls"')
        branch = urlencode({"per_page": 100, "page": 1, "branch": "staging"})
        self.github.serve(f"{self.root}/staging.yml/runs?{branch}",
                          {"workflow_runs": [{"id": 21, "event": "push", "head_branch": "staging"}]}, '"push"')
        data = self.runs(["staging.yml", "codeql.yml"])
        self.assertEqual(sorted(data), [11, 12, 21])
        expected = []
        for workflow in ("codeql.yml", "staging.yml"):
            expected += [f"{self.root}/{workflow}/runs?" + urlencode({"per_page": 100, "page": 1, **fields})
                         for fields in ({"branch": "main"}, {"branch": "staging"},
                                        {"event": "pull_request", "head_sha": "a" * 40})]
        self.assertEqual(self.workflow_paths(), sorted(expected))

    def test_release_pull_after_a_full_page_of_development_runs(self):
        endpoint = f"{self.root}/codeql.yml/runs?per_page=100&page="
        development = [{"id": n, "pull_requests": [{"number": n, "base": {"ref": "development"}}]}
                       for n in range(1, 101)]
        release = {"id": 101, "event": "pull_request", "head_branch": "feature", "conclusion": "failure",
                   "pull_requests": [{"number": 101, "base": {"ref": "staging"}}]}
        self.github.serve(endpoint + "1&event=pull_request", {"workflow_runs": development}, '"first"')
        self.github.serve(endpoint + "2&event=pull_request", {"workflow_runs": [release]}, '"second"')
        release["head_sha"] = "b" * 40
        self.serve_pulls([{"number": 101, "base": {"ref": "staging"}, "state": "open", "head": {"sha": "b" * 40}},
                          {"number": 1, "base": {"ref": "development"}, "state": "open", "head": {"sha": "c" * 40}}])
        query = "1&event=pull_request&head_sha=" + "b" * 40
        self.github.serve(endpoint + query, {"workflow_runs": [release]}, '"head"')
        self.assertEqual(self.runs(["staging.yml", "codeql.yml"]), {101: release})
        self.assertEqual([path for path in self.workflow_paths() if "event=" in path],
                         [f"{self.root}/{name}/runs?per_page=100&page={query}" for name in ("codeql.yml", "staging.yml")])

    def test_no_release_pull_reads_without_open_release_pulls(self):
        self.github.serve("/repos/sample/first/pulls?per_page=100&page=1&state=all&sort=updated&direction=desc",
                          [{"number": 12, "state": "closed", "base": {"ref": "staging"}, "head": {"sha": "a" * 40}}],
                          '"recent"')
        self.assertEqual(self.runs(["staging.yml", "codeql.yml"]), {})
        self.assertFalse(any("event=" in path for path in self.workflow_paths()))

    def test_one_named_workflow_keeps_the_branch_reads_alone(self):
        for setting in ("release.yml", ["release.yml"]):
            with self.subTest(setting=setting):
                self.serve_pulls([{"number": 1, "state": "open", "base": {"ref": "main"}, "head": {"sha": "a" * 40}}])
                self.github.rest_calls.clear()
                self.runs(setting)
                self.assertEqual(self.workflow_paths(), sorted(
                    f"{self.root}/release.yml/runs?" + urlencode({"per_page": 100, "page": 1, "branch": branch})
                    for branch in ("staging", "main")))
