import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from fleet.orca import Orca, OrcaError
from fleet.orca.adapter import launch_dispatch, launched, retry_id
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


def antigravity(selected, signed_in=None):
    return ok({"antigravity": {"activeAccountId": signed_in, "selectedAccountId": selected,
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

    def test_a_diverged_signed_in_account_does_not_hide_the_selection(self):
        runner = Runner(antigravity("previous", signed_in="target"), ok({}), antigravity("target", signed_in="target"),
                        ok({"dispatchId": "ctx_1", "effects": [{"kind": "terminal", "role": "agent", "id": "t1"}]}),
                        ok({}), antigravity("previous", signed_in="target"), ok({}))
        self.start(runner)
        selections = [argv[argv.index("--account") + 1] for argv in runner.calls if argv[2] == "select"]
        self.assertEqual(selections, ["target", "previous"])

    def test_confirmation_reads_the_selection_not_the_signed_in_account(self):
        runner = Runner(antigravity("previous", signed_in="other"), ok({}), antigravity("other", signed_in="target"),
                        ok({}), antigravity("previous", signed_in="target"))
        with self.assertRaisesRegex(OrcaError, "account selection did not match"):
            self.start(runner)


def grok():
    return ok({"grok": {"activeAccountId": "active"}})


class GoalFirstLaunchTest(unittest.TestCase):
    def start(self, runner):
        return Orca(runner).start_worker(
            worktree="/w", agent="grok", model="grok-4.7", effort="xhigh", brief="/goal Do it.", title="t",
            request="k", run="run_1", account="active", goal_first=True)

    def test_the_brief_is_the_launch_prompt_and_the_dispatch_comes_from_the_request(self):
        runner = Runner(grok(), ok({"outcome": {"kind": "terminal", "handle": "t1"}}), ok({}))
        started = self.start(runner)
        launch = runner.calls[1]
        self.assertEqual(launch[1:3], ["agent", "launch"])
        self.assertEqual(launch[launch.index("--prompt") + 1], "/goal Do it.")
        self.assertEqual(launch[launch.index("--retry-launch") + 1], retry_id("k"))
        self.assertEqual(launch[launch.index("--surface") + 1], "terminal")
        self.assertEqual(started, {"dispatch": launch_dispatch("k"), "terminal": "t1"})
        self.assertTrue(launched(started["dispatch"]))

    def test_a_refused_launch_takes_a_new_key_and_an_unknown_one_replays(self):
        with self.assertRaises(OrcaError) as caught:
            self.start(Runner(grok(), fail("invalid_argument")))
        self.assertTrue(caught.exception.refused)
        with self.assertRaises(OrcaError) as caught:
            self.start(Runner(grok(), fail("agent_session_operation_unknown", retrySafe=True, operationId="x")))
        self.assertFalse(caught.exception.refused)

    def test_a_chat_launch_has_no_terminal_to_lease(self):
        with self.assertRaisesRegex(OrcaError, "one agent terminal"):
            self.start(Runner(grok(), ok({"outcome": {"kind": "structured", "handle": "c1"}})))

    def test_a_launched_session_stops_by_closing_its_terminal(self):
        runner = Runner(ok({}), ok({}))
        Orca(runner).stop_worker(launch_dispatch("k"), "t1")
        Orca(runner).stop_worker("ctx_1", "t2")
        self.assertEqual([argv[1:5] for argv in runner.calls],
                         [["terminal", "close", "--terminal", "t1"], ["orchestration", "worker-stop", "--dispatch", "ctx_1"]])
