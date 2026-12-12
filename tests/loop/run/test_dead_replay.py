import json
from unittest.mock import patch

from fleet.orca import OrcaError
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
            raise OrcaError("terminal rename failed", "terminal_handle_stale")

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
