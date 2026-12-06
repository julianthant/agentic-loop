import json
import unittest

from fleet.orca import Orca, OrcaError
from tests.orca.support import Runner, ok


def active():
    return ok({"codex": {"activeAccountId": "active"}})


def fail(code, **data):
    return 1, json.dumps({"ok": False, "error": {"code": code, "data": data}})


class WorkerStartRefusalTest(unittest.TestCase):
    def start(self, runner):
        Orca(runner).start_worker(
            worktree="/w", agent="codex", model="sol", effort=None, brief="b", title="t",
            request="k", run="run_1", account="active")

    def test_a_refused_worker_start_is_not_safe_to_join(self):
        with self.assertRaises(OrcaError) as caught:
            self.start(Runner(active(), fail("consumer_fenced")))
        self.assertTrue(caught.exception.refused)
        self.assertIsNone(caught.exception.request)
        self.assertEqual(caught.exception.code, "consumer_fenced")

    def test_an_unknown_worker_start_names_the_request_to_join(self):
        with self.assertRaises(OrcaError) as caught:
            self.start(Runner(active(), fail("runtime_timeout", requestId="orca-request", retrySafe=True)))
        self.assertFalse(caught.exception.refused)
        self.assertEqual(caught.exception.request, "orca-request")

    def test_a_start_receipt_without_a_worker_is_not_a_refusal(self):
        runner = Runner(active(), ok({"dispatchId": "ctx_1", "effects": []}))
        with self.assertRaises(OrcaError) as caught:
            self.start(runner)
        self.assertFalse(caught.exception.refused)
        self.assertIsNone(caught.exception.request)
