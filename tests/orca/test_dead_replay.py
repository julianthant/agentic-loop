import unittest

from fleet.orca import Orca, OrcaError
from fleet.orca.launch import launch_operation, replay_worker
from tests.orca.support import Runner, ok, served_project
from tests.orca.test_worker_start import active, fail, launch


class ReplayTest(unittest.TestCase):
    def setUp(self):
        served_project(self)

    def test_invalid_connection_evidence_is_uncertain_without_retiring_the_request(self):
        receipt = {"dispatch": "worker", "terminal": "agent"}
        for reply in ({}, {"terminal": {}}, {"terminal": "agent"}, {"terminal": {"connected": "false"}},
                      {"terminal": {"connected": None}}, {"terminal": {"connected": 0}}):
            with self.subTest(reply=reply):
                result = replay_worker(Orca(Runner(ok(reply))), self.fail, worktree="/w", receipt=receipt)
                self.assertEqual(result.status, "uncertain")
                self.assertIsInstance(result.error, OrcaError)
                self.assertFalse(result.error.refused)
                self.assertIsNone(result.worker)

    def test_stale_rename_cannot_replace_a_live_pane_under_a_new_handle(self):
        listing = {"hostScope": {"hostIds": ["h"]},
                   "terminals": [{"handle": "t2", "recordedPaneKey": "p1"}]}
        runner = Runner(active(), launch(host="h"), fail("terminal_handle_stale"), ok(listing))
        with self.assertRaisesRegex(OrcaError, "pane may still be live") as caught:
            Orca(runner).start_worker(
                worktree="/w", agent="grok", model="grok-4.7", effort=None, brief="task", title="t",
                request="k", run="run_1", account="system", goal_first=True,
                operation=launch_operation("k", 1765000000000))
        self.assertFalse(caught.exception.refused)
        self.assertEqual([argv[2] for argv in runner.calls], ["list", "launch", "rename", "list"])

    def test_terminal_error_without_a_worker_receipt_does_not_confirm_a_refusal(self):
        for code in ("terminal_handle_stale", "terminal_not_found"):
            with self.subTest(code=code), self.assertRaises(OrcaError) as caught:
                Orca(Runner(active(), fail(code))).start_worker(
                    worktree="/w", agent="grok", model="grok-4.7", effort=None, brief="task", title="t",
                    request="k", run="run_1", account="system")
            self.assertFalse(caught.exception.refused)

    def test_incomplete_worktree_list_cannot_retire_a_legacy_receipt(self):
        receipt = {"dispatch": "launch-old", "terminal": "agent"}
        for listing in ({"hostScope": {"hostIds": "h"}, "terminals": []},
                        {"hostScope": {"hostIds": ["h"]}, "terminals": [None]},
                        {"hostScope": {"hostIds": ["h"]}, "terminals": [{"handle": "new", "dispatchId": "launch-old"}]},
                        {"hostScope": {"hostIds": ["h"]}, "truncated": True, "terminals": []},
                        {"hostScope": {"hostIds": ["h"], "omittedHostIds": ["other"]}, "terminals": []},
                        {"hostScope": {"hostIds": ["h"]}}, {"terminals": []}):
            with self.subTest(listing=listing):
                runner = Runner(fail("terminal_not_found"), ok(listing))
                result = replay_worker(Orca(runner), self.fail, worktree="/w", receipt=receipt)
                self.assertEqual(result.status, "uncertain")
                self.assertFalse(result.error.refused)

    def test_malformed_dispatch_cannot_rule_out_a_moved_legacy_worker(self):
        receipt = {"dispatch": "launch-old", "terminal": "agent"}
        for identity in (True, 1, {"id": "ctx_other"}, ["ctx_other"], "", " ", " launch-old", "ctx other"):
            with self.subTest(identity=identity):
                listing = {"hostScope": {"hostIds": ["h"]}, "terminals": [{"handle": "new", "dispatchId": identity}]}
                runner = Runner(fail("terminal_handle_stale"), ok(listing))
                result = replay_worker(Orca(runner), self.fail, worktree="/w", receipt=receipt)
                self.assertEqual(result.status, "uncertain")
                self.assertFalse(result.error.refused)

    def test_distinct_dispatch_rules_out_a_moved_legacy_worker(self):
        receipt = {"dispatch": "launch-old", "terminal": "agent"}
        listing = {"hostScope": {"hostIds": ["h"]}, "terminals": [{"handle": "new", "dispatchId": "ctx_other"}]}
        runner = Runner(fail("terminal_handle_stale"), ok(listing))
        result = replay_worker(Orca(runner), lambda: True, worktree="/w", receipt=receipt)
        self.assertEqual(result.status, "gone")

    def test_only_terminal_uncertainty_counts_toward_the_replay_bound(self):
        cases = (
            ((TimeoutError("account list"),), False, False),
            ((active(), fail("invalid_argument")), True, False),
            ((active(), launch("unconfirmed", host="h"), ok({})), True, False),
            ((active(), launch(), ok({"terminals": []}), TimeoutError("rename")), False, True),
        )
        for replies, refused, uncertain in cases:
            with self.subTest(replies=replies):
                result = replay_worker(
                    Orca(Runner(*replies)), self.fail, worktree="/w", agent="grok", model="grok-4.7",
                    effort=None, brief="task", title="t", request="k", run="run_1", account="system",
                    goal_first=True, operation=launch_operation("k", 1765000000000))
                self.assertEqual(result.error.refused, refused)
                self.assertEqual(result.terminal_unconfirmed, uncertain)
