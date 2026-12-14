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

    def test_each_named_workflow_is_read_by_release_branch_and_pull_request_base(self):
        def pull(number, base):
            return {"number": number, "base": {"ref": base}, "head": {"ref": f"feature-{number}"}}

        pulls = {"workflow_runs": [
            {"id": 11, "event": "pull_request", "head_branch": "feature-1", "pull_requests": [pull(1, "staging")]},
            {"id": 12, "event": "pull_request", "head_branch": "feature-2", "pull_requests": [pull(2, "main")]},
            {"id": 13, "event": "pull_request", "head_branch": "feature-3", "pull_requests": [pull(3, "development")]},
            {"id": 14, "event": "pull_request", "head_branch": "feature-4", "pull_requests": []},
        ]}
        query = urlencode({"per_page": 100, "page": 1, "event": "pull_request"})
        self.github.serve(f"{self.root}/codeql.yml/runs?{query}", pulls, '"pulls"')
        branch = urlencode({"per_page": 100, "page": 1, "branch": "staging"})
        self.github.serve(f"{self.root}/staging.yml/runs?{branch}",
                          {"workflow_runs": [{"id": 21, "event": "push", "head_branch": "staging"}]}, '"push"')
        data = self.runs(["staging.yml", "codeql.yml"])
        self.assertEqual(sorted(data), [11, 12, 21])
        expected = []
        for workflow in ("codeql.yml", "staging.yml"):
            expected += [f"{self.root}/{workflow}/runs?" + urlencode({"per_page": 100, "page": 1, **fields})
                         for fields in ({"branch": "main"}, {"branch": "staging"}, {"event": "pull_request"})]
        self.assertEqual(self.workflow_paths(), sorted(expected))

    def test_release_pull_after_a_full_page_of_development_runs(self):
        endpoint = f"{self.root}/codeql.yml/runs?per_page=100&page="
        development = [{"id": n, "pull_requests": [{"number": n, "base": {"ref": "development"}}]}
                       for n in range(1, 101)]
        release = {"id": 101, "event": "pull_request", "head_branch": "feature", "conclusion": "failure",
                   "pull_requests": [{"number": 101, "base": {"ref": "staging"}}]}
        self.github.serve(endpoint + "1&event=pull_request", {"workflow_runs": development}, '"first"')
        self.github.serve(endpoint + "2&event=pull_request", {"workflow_runs": [release]}, '"second"')
        self.assertEqual(self.runs(["staging.yml", "codeql.yml"]), {101: release})

    def test_one_named_workflow_keeps_the_branch_reads_alone(self):
        for setting in ("release.yml", ["release.yml"]):
            with self.subTest(setting=setting):
                self.github.rest_calls.clear()
                self.runs(setting)
                self.assertEqual(self.workflow_paths(), sorted(
                    f"{self.root}/release.yml/runs?" + urlencode({"per_page": 100, "page": 1, "branch": branch})
                    for branch in ("staging", "main")))
