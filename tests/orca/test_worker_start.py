import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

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


def antigravity(selected):
    return ok({"antigravity": {"activeAccountId": None, "selectedAccountId": selected,
                               "restoresSelectionAtLaunch": True}})


class AntigravitySelectionTest(unittest.TestCase):
    def setUp(self):
        home = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.object(Path, "home", return_value=Path(home)))

    def start(self, runner):
        Orca(runner).start_worker(
            worktree="/w", agent="antigravity", model="neon", effort=None, brief="b", title="t",
            request="k", run="run_1", account="target")

    def test_start_selects_the_leased_account_and_restores_the_previous_one(self):
        runner = Runner(antigravity("previous"), ok({}), antigravity("target"),
                        ok({"dispatchId": "ctx_1", "effects": [{"kind": "terminal", "role": "agent", "id": "t1"}]}),
                        ok({}), antigravity("previous"), ok({}))
        self.start(runner)
        self.assertEqual([argv[2] for argv in runner.calls],
                         ["list", "select", "list", "worker-start", "select", "list", "rename"])
        selections = [argv[argv.index("--account") + 1] for argv in runner.calls if argv[2] == "select"]
        self.assertEqual(selections, ["target", "previous"])

    def test_a_listing_with_neither_field_still_refuses(self):
        runner = Runner(ok({"antigravity": {"activeAccountId": None}}))
        with self.assertRaisesRegex(OrcaError, "no active account selection"):
            self.start(runner)
