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

    def test_failed_start_preserves_orcas_error_and_closes_only_created_terminals(self):
        receipt = {
            "status": "failed",
            "failedStage": "agent_ready",
            "message": "workspace routing discovery timed out",
            "effects": [
                {"kind": "terminal", "action": "reused", "id": "existing-pane"},
                {"kind": "terminal", "action": "created", "id": "failed-pane"},
            ],
            "residualResources": [
                {"kind": "terminal", "action": "created", "id": "failed-pane"},
                {"kind": "terminal", "action": "created", "id": "setup-pane"},
            ],
        }
        runner = Runner(active(), (1, json.dumps({"ok": True, "result": receipt})), ok({}), ok({}))
        with self.assertRaisesRegex(OrcaError, "workspace routing discovery timed out") as caught:
            self.start(runner)
        self.assertTrue(caught.exception.refused)
        self.assertEqual(
            [argv[4] for argv in runner.calls if argv[1:3] == ["terminal", "close"]],
            ["failed-pane", "setup-pane"],
        )

    def test_start_failure_uses_stderr_when_the_receipt_has_no_message(self):
        runner = Runner(active(), (1, json.dumps({"ok": False}), "provider sign-in failed\n"))
        with self.assertRaisesRegex(OrcaError, "provider sign-in failed"):
            self.start(runner)

    def test_unknown_outcome_does_not_close_a_potentially_live_worker(self):
        receipt = {"status": "outcome_unknown",
                   "effects": [{"kind": "terminal", "action": "created", "id": "maybe-live"}]}
        runner = Runner(active(), (1, json.dumps({"ok": True, "result": receipt})))
        with self.assertRaises(OrcaError) as caught:
            self.start(runner)
        self.assertFalse(caught.exception.refused)
        self.assertEqual(len(runner.calls), 2)


READY = {"dispatchId": "dispatch", "effects": [{"kind": "terminal", "role": "agent", "id": "worker-pane"}]}


class WorkerAccountTest(unittest.TestCase):
    def start(self, runner, agent, *, reselect=False, account="active"):
        home = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.object(Path, "home", return_value=Path(home)))
        return Orca(runner).start_worker(
            worktree="/w", agent=agent, model="model", effort=None, brief="b", title="t",
            request="k", run="run_1", account=account, reselect=reselect)

    def test_claude_account_comes_from_the_started_terminals_profile(self):
        listing = ok({"claude": {"activeAccountId": "active", "accounts": [
            {"id": "active", "home": "/profiles/active"}, {"id": "other", "home": "/profiles/other"},
        ]}})
        runner = Runner(listing, ok(READY), (0, '["/profiles/other"]'), listing, ok({}))
        self.assertEqual(self.start(runner, "claude")["account"], "other")
        self.assertEqual(runner.calls[2][-1], "worker-pane")

    def test_retry_selects_even_when_active_then_reads_back_after_launch(self):
        observed = ok({"codex": {"activeAccountId": "other"}})
        runner = Runner(active(), ok({}), active(), ok(READY), observed, ok({}))
        self.assertEqual(self.start(runner, "codex", reselect=True)["account"], "other")
        self.assertEqual([argv[2] for argv in runner.calls], ["list", "select", "list", "worker-start", "list", "rename"])

    def test_start_prefers_the_account_named_in_the_worker_receipt(self):
        runner = Runner(active(), ok(READY | {"accountId": "other"}), ok({}))
        self.assertEqual(self.start(runner, "codex")["account"], "other")

    def test_unready_codex_start_is_stopped_before_restoring_the_account(self):
        borrowed = ok({"codex": {"activeAccountId": "borrowed"}})
        receipt = READY | {"state": "starting", "stage": "agent_not_ready",
                           "effects": [READY["effects"][0] | {"action": "created"}]}
        runner = Runner(active(), ok({}), borrowed, (1, json.dumps({"ok": True, "result": receipt})),
                        ok({"processAction": "closed_agent_terminal"}), ok({}), active())

        def check_deadline(argv, timeout):
            if argv[2] == "worker-start":
                self.assertEqual(int(argv[argv.index("--timeout-ms") + 1]), 120_000)
                self.assertGreater(timeout, 120)
            return runner(argv, timeout)

        with self.assertRaisesRegex(OrcaError, "agent_not_ready") as caught:
            self.start(check_deadline, "codex", account="borrowed")
        self.assertTrue(caught.exception.refused)
        self.assertEqual([argv[2] for argv in runner.calls],
                         ["list", "select", "list", "worker-start", "worker-stop", "select", "list"])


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
                        antigravity("target"), ok({}), antigravity("previous"), ok({}))
        self.start(runner)
        self.assertEqual([argv[2] for argv in runner.calls],
                         ["list", "select", "list", "worker-start", "list", "select", "list", "rename"])
        selections = [argv[argv.index("--account") + 1] for argv in runner.calls if argv[2] == "select"]
        self.assertEqual(selections, ["target", "previous"])

    def test_a_listing_with_neither_field_still_refuses(self):
        runner = Runner(ok({"antigravity": {"activeAccountId": None}}))
        with self.assertRaisesRegex(OrcaError, "no active account selection"):
            self.start(runner)

    def test_a_diverged_signed_in_account_does_not_hide_the_selection(self):
        runner = Runner(antigravity("previous", signed_in="target"), ok({}), antigravity("target", signed_in="target"),
                        ok({"dispatchId": "ctx_1", "effects": [{"kind": "terminal", "role": "agent", "id": "t1"}]}),
                        antigravity("target", signed_in="target"), ok({}),
                        antigravity("previous", signed_in="target"), ok({}))
        self.start(runner)
        selections = [argv[argv.index("--account") + 1] for argv in runner.calls if argv[2] == "select"]
        self.assertEqual(selections, ["target", "previous"])

    def test_confirmation_reads_the_selection_not_the_signed_in_account(self):
        runner = Runner(antigravity("previous", signed_in="other"), ok({}), antigravity("other", signed_in="target"),
                        ok({}), antigravity("previous", signed_in="target"))
        with self.assertRaisesRegex(OrcaError, "account selection did not match"):
            self.start(runner)
