import json
from unittest.mock import patch

from fleet.orca import OrcaError
from fleet.orca.launch import WorkerTerminalGone
from fleet.store import open_project
from tests.cli.controls_support import ControlsCase

from .test_review_rounds import ReviewCase


class StandaloneReplayTest(ControlsCase):
    def test_plan_and_audit_replace_only_the_dead_worker(self):
        for command in (("plan", "start", "--issue", "12"), ("audit", "start")):
            with self.subTest(command=command):
                first = self.fleet(*command)
                self.assertEqual(first[0], 0, first[2])
                self.assertEqual(self.fleet(*command), first)
                old = json.loads(first[1])
                self.orca.close_terminal(old["terminal"])
                del self.orca.titles[old["terminal"]]
                count = len(self.orca.workers)

                code, output, error = self.fleet(*command)
                self.assertEqual(code, 0, error)
                replacement = json.loads(output)
                self.assertNotEqual(replacement["terminal"], old["terminal"])
                self.assertEqual(len(self.orca.workers), count + 1)
                initial, live, dead, retry = self.starts()[-4:]
                self.assertEqual(initial["request"], live["request"])
                self.assertEqual(initial["request"], dead["request"])
                self.assertNotEqual(initial["request"], retry["request"])
                self.assertEqual(self.fleet(*command)[1], output)
                self.assertEqual(len(self.orca.workers), count + 1)

    def test_unknown_terminal_status_keeps_the_original_request(self):
        command = ("plan", "start", "--issue", "12")
        first = self.fleet(*command)
        self.orca.fail_next("show_terminal", code="runtime_timeout")
        self.assertNotEqual(self.fleet(*command)[0], 0)
        self.assertEqual(self.fleet(*command), first)
        self.assertEqual(len(self.orca.workers), 1)


class ReviewerReplayTest(ReviewCase):
    def test_no_started_report_or_lease_for_gone_receipts(self):
        orca = self.orcas["mac"]
        start = orca.start_worker
        records = []
        self.loop.log_actions = records.extend

        def gone(**fields):
            receipt = start(**fields)
            orca.close_terminal(receipt["terminal"])
            orca.titles.pop(receipt["terminal"], None)
            raise WorkerTerminalGone("terminal rename failed", "terminal_handle_stale")

        with patch.object(orca, "start_worker", side_effect=gone):
            self.green()
            self.check()
        states = [row["state"] for row in records if row["kind"] == "review"]
        self.assertIn("starting", states)
        self.assertNotIn("started", states)
        self.assertTrue(any(state.startswith("failed") for state in states))
        self.assertEqual(self.leases(), [])
        self.clock.now += 61
        self.check()
        self.assertIn(self.reviewer().session.terminal, orca.titles)


class CoderRoundReplayTest(ReviewCase):
    def test_fix_reports_success_only_after_a_live_coder_binds(self):
        self.green()
        with open_project(self.project.database) as store:
            store.forget_parked_coder(store.parked_coder(1))
        self.assertTrue(self.verdict("FIX")["accepted"])
        orca = self.orcas["mac"]
        launch = orca.start_worker
        requests, records = [], []
        self.loop.log_actions = records.extend

        def gone(**fields):
            receipt = launch(**fields)
            requests.append(fields["request"])
            orca.close_terminal(receipt["terminal"])
            orca.titles.pop(receipt["terminal"], None)
            if len(requests) == 1:
                raise OrcaError("reply lost")
            raise WorkerTerminalGone("terminal rename failed", "terminal_handle_stale")

        def states():
            return [row["state"] for row in records if row["kind"] == "fix_round"]

        with patch.object(orca, "start_worker", side_effect=gone):
            for _ in range(4):
                self.check()
            self.clock.now += 61
            self.check()
            self.check()
        original, replay, retry = requests
        self.assertEqual(original, replay)
        self.assertNotEqual(replay, retry)
        self.assertIn("starting", states())
        self.assertFalse(any(state.startswith("started") for state in states()))
        self.assertTrue(any(state.startswith("failed") and "terminal rename failed" in state for state in states()))
        self.assertEqual(self.leases(), [])

        self.clock.now += 121
        self.check()
        [lease] = self.leases()
        self.assertIn(lease.session.terminal, orca.titles)
        self.check()
        self.assertEqual(states().count("started"), 1)
