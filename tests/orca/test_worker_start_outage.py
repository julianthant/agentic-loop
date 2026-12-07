import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from fleet.accounts.usage import launch_outage
from fleet.orca import Orca, OrcaError
from tests.orca.support import Runner, ok
from tests.orca.test_worker_start import DISCOVERY_SCREEN, STOPPED, active, unobserved_start


class WorkerStartOutageTest(unittest.TestCase):
    def start(self, runner):
        home = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.object(Path, "home", return_value=Path(home)))
        return Orca(runner).start_worker(worktree="/w", agent="codex", model="sol", effort=None, brief="b", title="t",
                                         request="k", run="run_1", account="active")

    def test_a_refused_request_conflict_quoting_a_provider_diagnostic_is_no_outage(self):
        runner = Runner(active(), (1, json.dumps({"ok": False, "error": {
            "code": "retry_not_replayable", "message": "prior attempt reported Refresh failed: RPC timeout"}})))
        with self.assertRaises(OrcaError) as caught:
            self.start(runner)
        self.assertTrue(caught.exception.refused)
        self.assertIsNone(launch_outage(caught.exception))

    def test_a_second_confirmed_discovery_timeout_carries_its_diagnostic(self):
        runner = Runner(active(), unobserved_start(), DISCOVERY_SCREEN, ok(STOPPED),
                        unobserved_start("second-dispatch", "second-pane"), DISCOVERY_SCREEN,
                        ok(STOPPED | {"dispatchId": "second-dispatch"}))
        with patch("time.sleep"), self.assertRaises(OrcaError) as caught:
            self.start(runner)
        self.assertTrue(caught.exception.refused)
        self.assertEqual(getattr(caught.exception, "provider_diagnostic", None),
                         "account/read failed: workspace routing discovery timed out (code -32603)")
        self.assertEqual(launch_outage(caught.exception), "discovery timed out")


def refusal(code, message):
    return 1, json.dumps({"ok": False, "error": {"code": code, "message": message}})


class Clock:
    def __init__(self, now):
        self.now = now

    def time(self):
        return self.now

    def sleep(self, seconds):
        pass


class AdvancingRunner(Runner):
    def __init__(self, clock, *replies):
        super().__init__(*replies)
        self.clock = clock

    def __call__(self, argv, timeout):
        if "worker-stop" in argv:
            self.clock.now += 40
        return super().__call__(argv, timeout)


class DiscoveryEvidenceTest(unittest.TestCase):
    def start(self, *replies, account="active"):
        self.clock = Clock(100)
        home = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.object(Path, "home", return_value=Path(home)))
        self.enterContext(patch("fleet.orca.failure.time", self.clock))
        with self.assertRaises(OrcaError) as caught:
            Orca(AdvancingRunner(self.clock, *replies)).start_worker(
                worktree="/w", agent="codex", model="sol", effort=None, brief="b", title="t", request="k",
                run="run_1", account=account)
        return caught.exception

    def assert_discovery_evidence(self, error, at=100):
        self.assertEqual(getattr(error, "provider_diagnostic", None),
                         "account/read failed: workspace routing discovery timed out (code -32603)")
        self.assertEqual(getattr(error, "observed_at", None), at)
        self.assertEqual(launch_outage(error), "discovery timed out")

    def test_an_unconfirmed_stop_keeps_the_diagnostic_and_the_request_pending(self):
        error = self.start(active(), unobserved_start(), DISCOVERY_SCREEN, ok(STOPPED | {"state": "running"}))
        self.assert_discovery_evidence(error)
        self.assertFalse(error.refused)

    def test_a_failing_stop_call_keeps_the_diagnostic_and_the_request_pending(self):
        error = self.start(active(), unobserved_start(), DISCOVERY_SCREEN, refusal("internal", "stop failed"))
        self.assert_discovery_evidence(error)
        self.assertFalse(error.refused)

    def test_an_unrelated_second_attempt_failure_keeps_the_first_diagnostic_and_its_time(self):
        error = self.start(active(), unobserved_start(), DISCOVERY_SCREEN, ok(STOPPED),
                           refusal("worktree_missing", "no worktree at /w"))
        self.assert_discovery_evidence(error)

    def test_a_stop_receipt_replayed_after_the_terminal_closed_carries_no_evidence(self):
        error = self.start(active(), unobserved_start(), refusal("terminal_not_found", "gone"),
                           ok({"state": "completed", "method": "orchestration.workerStop", "receipt": STOPPED}),
                           refusal("worktree_missing", "no worktree at /w"))
        self.assertIsNone(getattr(error, "provider_diagnostic", None))
        self.assertIsNone(launch_outage(error))

    def test_an_account_select_failure_is_not_provider_evidence(self):
        selecting = self.start(active(), refusal("internal", "Refresh failed: RPC timeout"),
                               ok({}), active(), account="other")
        restoring = self.start(active(), ok({}), ok({"codex": {"activeAccountId": "other"}}),
                               refusal("worktree_missing", "no worktree at /w"),
                               refusal("internal", "Refresh failed: RPC timeout"), account="other")
        self.assertIn("account select", str(selecting))
        self.assertIn("account select", str(restoring))
        self.assertIsNone(launch_outage(selecting))
        self.assertIsNone(launch_outage(restoring))
