import base64
import json
from types import SimpleNamespace
from unittest import TestCase

from fleet.github.client import GitHub, GitHubError
from fleet.github.proofs import dispatch, dispatchable

REPO = "owner/app"


class FakeRun:
    def __init__(self, replies):
        self.replies, self.calls = replies, []

    def __call__(self, args, payload):
        path = args[args.index("--method") + 2]
        self.calls.append((args[args.index("--method") + 1], path, json.loads(payload or b"{}")))
        code, body = self.replies[path]
        return SimpleNamespace(returncode=code, stdout=json.dumps(body).encode(), stderr=b"")


def workflow_file(text):
    return {"content": base64.b64encode(text.encode()).decode(), "encoding": "base64"}


class ProofWorkflowTest(TestCase):
    def replies(self, **changes):
        replies = {f"repos/{REPO}/actions/workflows/package.yml": (0, {"state": "active", "path": ".github/workflows/package.yml"}),
                   f"repos/{REPO}": (0, {"default_branch": "trunk"}),
                   f"repos/{REPO}/contents/.github/workflows/package.yml?ref=trunk":
                       (0, workflow_file("on:\n  workflow_dispatch:\n"))}
        return FakeRun(replies | changes)

    def test_dispatchable_reads_the_workflow_file_on_the_default_branch(self):
        run = self.replies()
        self.assertTrue(dispatchable(REPO, "package.yml", GitHub(run)))
        self.assertIn(("GET", f"repos/{REPO}/contents/.github/workflows/package.yml?ref=trunk", {}), run.calls)

    def test_missing_disabled_or_undispatchable_workflow_fails_closed(self):
        workflow = f"repos/{REPO}/actions/workflows/package.yml"
        contents = f"repos/{REPO}/contents/.github/workflows/package.yml?ref=trunk"
        for change in ({workflow: (0, {"state": "disabled_manually", "path": ".github/workflows/package.yml"})},
                       {workflow: (0, {"state": "active", "path": ".github/workflows/other.yml"})},
                       {f"repos/{REPO}": (0, {"default_branch": None})},
                       {contents: (0, workflow_file("on: pull_request\n"))}, {contents: (0, {"content": None})}):
            with self.subTest(change=change):
                self.assertFalse(dispatchable(REPO, "package.yml", GitHub(self.replies(**change))))
        for change in ({workflow: (1, {"message": "Not Found"})}, {contents: (1, {"message": "Not Found"})}):
            with self.subTest(change=change), self.assertRaises(GitHubError):
                dispatchable(REPO, "package.yml", GitHub(self.replies(**change)))

    def test_dispatch_targets_the_batch_branch_and_returns_the_run_id(self):
        path = f"repos/{REPO}/actions/workflows/package.yml/dispatches"
        run = FakeRun({path: (0, {"workflow_run_id": 300})})
        self.assertEqual(dispatch(REPO, "package.yml", "landing/batch/1-abc", GitHub(run)), 300)
        self.assertEqual(run.calls, [("POST", path, {"ref": "landing/batch/1-abc", "return_run_details": True})])
        self.assertIsNone(dispatch(REPO, "package.yml", "landing/batch/1-abc", GitHub(FakeRun({path: (0, {})}))))
