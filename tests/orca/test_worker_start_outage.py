import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from fleet.accounts.usage import launch_evidence, launch_outage
from fleet.orca import Orca, OrcaError
from tests.orca.support import Runner, ok, served_project, target
from tests.orca.test_worker_start import DISCOVERY_SCREEN, STOPPED, active, unobserved_start


class WorkerStartOutageTest(unittest.TestCase):
    def setUp(self):
        served_project(self)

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
        runner = Runner(active(), unobserved_start(), DISCOVERY_SCREEN, target(), ok(STOPPED),
                        unobserved_start("second-dispatch", "second-pane"), DISCOVERY_SCREEN, target("second-pane"),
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
        if argv[1:3] == ["terminal", "close"]:
            self.clock.now += 40
        return super().__call__(argv, timeout)


class DiscoveryEvidenceTest(unittest.TestCase):
    def setUp(self):
        served_project(self)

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
        error = self.start(active(), unobserved_start(), DISCOVERY_SCREEN, target(), ok(STOPPED | {"state": "running"}))
        self.assert_discovery_evidence(error)
        self.assertFalse(error.refused)

    def test_a_failing_stop_call_keeps_the_diagnostic_and_the_request_pending(self):
        error = self.start(active(), unobserved_start(), DISCOVERY_SCREEN, target(), refusal("internal", "stop failed"))
        self.assert_discovery_evidence(error)
        self.assertFalse(error.refused)

    def test_an_unrelated_second_attempt_failure_keeps_the_first_diagnostic_and_its_time(self):
        error = self.start(active(), unobserved_start(), DISCOVERY_SCREEN, target(), ok(STOPPED),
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

    def test_a_request_conflict_on_the_stop_keeps_the_first_diagnostic(self):
        error = self.start(active(), unobserved_start(), DISCOVERY_SCREEN, target(), refusal("request_mismatch", "stop key reused"))
        self.assertEqual(launch_evidence(error), ("discovery timed out", 100))

    def test_a_request_conflict_on_the_second_start_keeps_the_first_diagnostic(self):
        error = self.start(active(), unobserved_start(), DISCOVERY_SCREEN, target(), ok(STOPPED),
                           refusal("retry_not_replayable", "prior attempt reported Refresh failed: RPC timeout"))
        self.assertEqual(launch_evidence(error), ("discovery timed out", 100))

    def test_a_failing_restore_keeps_the_first_diagnostic(self):
        error = self.start(active(), ok({}), ok({"codex": {"activeAccountId": "other"}}), unobserved_start(),
                           DISCOVERY_SCREEN, target(), ok(STOPPED), refusal("worktree_missing", "no worktree at /w"),
                           refusal("internal", "Refresh failed: RPC timeout"), account="other")
        self.assertIn("account select", str(error))
        self.assertEqual(launch_evidence(error), ("discovery timed out", 100))

    def test_a_cleanup_timeout_never_turns_a_non_network_failure_into_a_timeout(self):
        error = self.start(active(), (1, json.dumps({"ok": True, "result": {
            "state": "starting", "dispatchId": "d", "lastError": {"code": "internal", "message": "Refresh failed: token revoked"}}})),
            refusal("internal", "worker-stop timed out"))
        self.assertIn("could not close the failed launch shell", str(error))
        self.assertIsNone(launch_evidence(error))

    def test_cleanup_requires_a_terminal_and_preserves_the_provider_failure_on_timeout(self):
        receipt = {"state": "starting", "dispatchId": "d", "lastError": "token revoked"}
        missing = self.start(active(), (1, json.dumps({"ok": True, "result": receipt})))
        self.assertIn("missing or ambiguous terminal", str(missing))
        self.assertFalse(missing.refused)
        receipt["effects"] = [{"kind": "terminal", "role": "agent", "action": "created", "id": "failed-pane"}]
        error = self.start(active(), (1, json.dumps({"ok": True, "result": receipt})), target(), refusal("internal", "worker-stop timed out"))
        self.assertIn("worker-stop timed out", str(error))
        self.assertIn("token revoked", str(error))
        self.assertIsNone(launch_evidence(error))

    def test_the_tail_is_timestamped_when_it_is_read(self):
        self.clock = Clock(100)
        screen = [DISCOVERY_SCREEN]

        class Tail(list):
            def __iter__(tail):
                self.clock.now += 30
                return super().__iter__()

        def read_tail(orca, terminal, lines=None):
            return Tail(json.loads(screen[0][1])["result"]["terminal"]["tail"])

        self.enterContext(patch.object(Orca, "read_tail", read_tail))
        error = self.start(active(), unobserved_start(), target(), ok(STOPPED | {"state": "running"}))
        self.assertEqual(launch_evidence(error), ("discovery timed out", 100))


class SignInLaunchTest(unittest.TestCase):
    def test_a_sign_in_code_from_account_select_is_no_launch_evidence(self):
        error = OrcaError("account select failed (exit 1): sign_in_required: log in again", "sign_in_required")
        error.refused = True
        self.assertIsNone(launch_evidence(error))

    def test_a_sign_in_refusal_from_the_worker_start_is_target_evidence_whatever_the_outcome(self):
        error = OrcaError("orchestration worker-start failed (exit 1): sign_in_required: log in", "sign_in_required")
        error.observed_at = 140
        self.assertEqual(launch_evidence(error), ("sign-in", 140))
        error = OrcaError("orchestration worker-start failed (exit 1): internal: Not logged in. Please run /login", "internal")
        error.observed_at = 150
        self.assertEqual(launch_evidence(error), ("sign-in", 150))
