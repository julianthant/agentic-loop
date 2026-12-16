import json
from types import SimpleNamespace
from unittest import TestCase

from fleet.github.client import GitHub
from fleet.github.proofs import dispatch

REPO = "owner/app"
PATH = f"repos/{REPO}/actions/workflows/package.yml/dispatches"


class FakeRun:
    def __init__(self, body):
        self.body, self.calls = body, []

    def __call__(self, args, payload):
        self.calls.append((args[args.index("--method") + 1], args[args.index("--method") + 2], json.loads(payload)))
        return SimpleNamespace(returncode=0, stdout=json.dumps(self.body).encode(), stderr=b"")


class DispatchTest(TestCase):
    def test_dispatch_sends_the_correlation_key_on_the_batch_branch_and_returns_the_run_id(self):
        run = FakeRun({"workflow_run_id": 300})
        self.assertEqual(dispatch(REPO, "package.yml", "landing/batch/1-abc", {"fleet_batch": "k" * 32}, GitHub(run)), 300)
        self.assertEqual(run.calls, [("POST", PATH, {"ref": "landing/batch/1-abc", "inputs": {"fleet_batch": "k" * 32},
                                                     "return_run_details": True})])
        for body in ({}, {"workflow_run_id": "300"}, {"workflow_run_id": 0}):
            with self.subTest(body=body):
                self.assertIsNone(dispatch(REPO, "package.yml", "landing/batch/1-abc", {"fleet_batch": "k" * 32}, GitHub(FakeRun(body))))
