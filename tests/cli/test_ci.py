import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from types import SimpleNamespace
from unittest.mock import patch

from fleet.cli import main

REPO = "team/project"
BRANCH = "task/review/retry"
SHA = "a" * 40
RUN = {"id": 31, "head_sha": SHA, "head_branch": BRANCH, "path": ".github/workflows/ci.yml",
       "head_repository": {"full_name": REPO}, "run_number": 13, "run_attempt": 1,
       "status": "completed", "conclusion": "failure"}
CANCELLED_JOB = {
    "run_id": 31, "run_attempt": 1, "head_sha": SHA, "status": "completed", "conclusion": "cancelled",
    "steps": [
        {"name": "Set up job", "status": "completed", "conclusion": "success"},
        {"name": "Run actions/checkout@v7", "status": "completed", "conclusion": "success"},
        {"name": "Run actions/setup-node@v7", "status": "completed", "conclusion": "success"},
        {"name": "Run npm ci", "status": "in_progress", "conclusion": None},
        {"name": "Lint README.md and docs, and check their links", "status": "pending", "conclusion": None},
    ],
}
LEASE = {"role": "coder", "session": {"dispatch": "ctx_coder", "terminal": "term_coder",
                                      "route": "codex/gpt-6/high"}}
REASON = "team/project#42"


class RerunTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name)
        self.project = {"repository": REPO, "task_ci_workflow": "ci.yml", "allow_ci_rerun": True}
        self.issue = {"number": 14, "body": f"Branch: `{BRANCH}`", "state": "open", "leases": [LEASE], "comments": []}
        self.runs = [dict(RUN)]
        self.jobs = {"stale": False, "error": None, "data": [CANCELLED_JOB]}
        self.branch_sha = SHA
        self.head_during_job_read = SHA
        self.fail_comment = self.fail_rerun = False
        self.reruns = []

    def tracking(self, request, timeout):
        route = request.full_url.split("/api/", 1)[1].split("?", 1)[0]
        result = {
            "projects": [self.project],
            "issues": {"stale": False, "data": self.issue},
            "jobs": self.jobs,
        }[route]
        if route == "issues":
            self.assertEqual(parse_qs(urlsplit(request.full_url).query).get("fresh"), ["1"])
        if route == "jobs":
            self.assertEqual(parse_qs(urlsplit(request.full_url).query), {"repo": [REPO], "number": ["31"]})
            self.branch_sha = self.head_during_job_read
        return io.BytesIO(json.dumps(result).encode())

    def github(self, argv, **kwargs):
        method, path = argv[3:5]
        result = {}
        if method == "GET" and path == f"repos/{REPO}/git/ref/heads/{BRANCH}":
            result = {"object": {"sha": self.branch_sha}}
        elif method == "GET" and urlsplit(path).path == f"repos/{REPO}/actions/workflows/ci.yml/runs":
            self.assertEqual(parse_qs(urlsplit(path).query)["head_sha"], [SHA])
            result = {"total_count": len(self.runs), "workflow_runs": self.runs}
        elif method == "POST" and path == f"repos/{REPO}/issues/14/comments":
            if self.fail_comment:
                return SimpleNamespace(returncode=1, stdout=b"", stderr=b"comment failed")
            body = json.loads(kwargs["input"])["body"]
            self.issue["comments"].append({"body": body, "author_association": "OWNER"})
            result = {"html_url": "https://github.com/team/project/issues/14#issuecomment-1"}
        elif method == "POST" and path == f"repos/{REPO}/actions/runs/31/rerun-failed-jobs":
            self.reruns.append(path)
            return SimpleNamespace(returncode=int(self.fail_rerun), stdout=b"", stderr=b"")
        else:
            self.fail(f"unexpected GitHub request: {argv}")
        return SimpleNamespace(returncode=0, stdout=json.dumps(result).encode(), stderr=b"")

    def invoke(self, reason=REASON):
        env = {"FLEET_API_URL": "http://tracking.test", "FLEET_REPO": REPO, "FLEET_ISSUE": "14",
               "FLEET_ROLE": "coder", "FLEET_DISPATCH_ID": "ctx_coder", "ORCA_TERMINAL_HANDLE": "term_coder"}
        out = io.StringIO()
        with (patch.dict(os.environ, env, clear=True), patch("fleet.cli.track.urlopen", self.tracking),
              patch("fleet.github.client.subprocess.run", self.github),
              patch("fleet.orca.custody.Path.home", return_value=self.home),
              redirect_stdout(out), redirect_stderr(out)):
            try:
                code = main(["ci", "rerun", SHA, "--reason", reason])
            except SystemExit as error:
                code = error.code
        return code, out.getvalue()

    def test_reruns_only_failed_jobs_once_and_logs_reason_on_ticket(self):
        code, output = self.invoke()
        self.assertEqual(code, 0, output)
        self.assertEqual(self.reruns, [f"repos/{REPO}/actions/runs/31/rerun-failed-jobs"])
        self.assertEqual(len(self.issue["comments"]), 1)
        self.assertIn(REASON, self.issue["comments"][0]["body"])
        self.assertIn(SHA, self.issue["comments"][0]["body"])
        self.assertTrue(self.issue["comments"][0]["body"].endswith("\n\nPosted by Codex (coder)"))

        code, output = self.invoke()
        self.assertEqual(code, 1, output)
        self.assertIn("already", output)
        self.assertEqual(len(self.reruns), 1)
        self.assertEqual(len(self.issue["comments"]), 1)

    def assert_refused_without_write(self, message, *, reason=REASON, expected_code=1):
        code, output = self.invoke(reason)
        self.assertEqual(code, expected_code, output)
        self.assertIn(message, output)
        self.assertEqual(self.reruns, [])
        self.assertEqual(self.issue["comments"], [])

    def test_project_can_disable_reruns(self):
        self.project["allow_ci_rerun"] = False
        self.assert_refused_without_write("disabled")

    def test_only_the_current_coder_can_rerun(self):
        self.issue["leases"] = []
        self.assert_refused_without_write("does not hold the coder lease")

    def test_refuses_a_head_that_was_replaced(self):
        self.branch_sha = "b" * 40
        self.assert_refused_without_write("not the pushed task head")

    def test_reruns_cancelled_setup_once_and_logs_reason(self):
        self.runs = [RUN | {"conclusion": "cancelled"}]
        code, output = self.invoke()
        self.assertEqual(code, 0, output)
        self.assertEqual(self.reruns, [f"repos/{REPO}/actions/runs/31/rerun-failed-jobs"])
        self.assertEqual(len(self.issue["comments"]), 1)
        self.assertIn(REASON, self.issue["comments"][0]["body"])
        code, output = self.invoke()
        self.assertEqual(code, 1, output)
        self.assertIn("already has a logged CI rerun", output)
        self.assertEqual(len(self.reruns), 1)
        self.assertEqual(len(self.issue["comments"]), 1)

    def test_refuses_if_any_cancelled_job_started_a_check(self):
        self.runs = [RUN | {"conclusion": "cancelled"}]
        for status, conclusion in (("in_progress", None), ("completed", "success"), ("completed", "cancelled")):
            with self.subTest(status=status, conclusion=conclusion):
                check = CANCELLED_JOB["steps"][-1] | {"status": status, "conclusion": conclusion}
                self.jobs["data"] = [CANCELLED_JOB, CANCELLED_JOB | {"steps": [check]}]
                self.assert_refused_without_write("not cancelled before checks")

    def test_refuses_cancelled_setup_when_a_new_push_supersedes_it(self):
        self.runs = [RUN | {"conclusion": "cancelled"}]
        self.head_during_job_read = "b" * 40
        self.assert_refused_without_write("not the pushed task head")

    def test_refuses_cancelled_setup_without_fresh_first_attempt_steps(self):
        self.runs = [RUN | {"conclusion": "cancelled"}]
        for sample in (self.jobs | {"stale": True}, self.jobs | {"data": []},
                       self.jobs | {"data": [CANCELLED_JOB | {"steps": []}]},
                       self.jobs | {"data": [CANCELLED_JOB | {"run_attempt": 2}]}):
            with self.subTest(sample=sample):
                self.jobs = sample
                self.assert_refused_without_write("not cancelled before checks")

    def test_refuses_if_the_latest_run_is_green_or_still_running(self):
        for status, conclusion in (("completed", "success"), ("in_progress", None)):
            with self.subTest(status=status, conclusion=conclusion):
                self.runs = [RUN, RUN | {"id": 32, "run_number": 14, "status": status, "conclusion": conclusion}]
                self.assert_refused_without_write("no completed failed first attempt")

    def test_refuses_a_previous_rerun_even_with_a_new_run_id(self):
        self.runs = [RUN | {"run_attempt": 2}, RUN | {"id": 32, "run_number": 14}]
        self.assert_refused_without_write("already had a CI rerun")

    def test_reason_must_reference_an_issue_or_url(self):
        self.assert_refused_without_write("expected an issue reference", reason="please retry", expected_code=2)

    def test_comment_failure_prevents_rerun(self):
        self.fail_comment = True
        self.assert_refused_without_write("comment failed")

    def test_uncertain_rerun_keeps_the_reservation(self):
        self.fail_rerun = True
        code, output = self.invoke("https://status.example.org/incidents/42")
        self.assertEqual(code, 1, output)
        self.assertIn("reserved at", output)
        code, output = self.invoke()
        self.assertEqual(code, 1, output)
        self.assertIn("already has a logged CI rerun", output)
        self.assertEqual(len(self.issue["comments"]), 1)
        self.assertEqual(len(self.reruns), 1)
