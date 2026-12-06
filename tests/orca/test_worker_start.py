import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from fleet.orca import Orca, OrcaError
from fleet.orca.launch import launch_dispatch, launch_operation, launched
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


def launch(prompt="handed-to-terminal", host=None):
    outcome = {"kind": "terminal", "handle": "t1", "paneKey": "p1", **({"executionHostId": host} if host else {})}
    return ok({"outcome": outcome, "prompt": {"outcome": prompt}})


OPERATION = launch_operation("k", 1765000000000)


class GoalFirstLaunchTest(unittest.TestCase):
    def start(self, runner, **launch_host):
        return Orca(runner).start_worker(
            worktree="/w", agent="grok", model="grok-4.7", effort="xhigh", brief="/goal Do it.", title="t",
            request="k", run="run_1", account="active", goal_first=True, operation=OPERATION, **launch_host)

    def test_the_operation_id_matches_orcas_retry_launch_format(self):
        self.assertRegex(OPERATION, r"^\d{13}-[0-9a-f]{32}$")
        self.assertEqual(OPERATION, launch_operation("k", 1765000000000))
        self.assertNotEqual(OPERATION[14:], launch_operation("k2", 1765000000000)[14:])

    def test_the_brief_is_the_launch_prompt_and_the_dispatch_comes_from_the_request(self):
        runner = Runner(grok(), launch(), ok({}))
        started = self.start(runner)
        argv = runner.calls[1]
        self.assertEqual(argv[1:3], ["agent", "launch"])
        self.assertEqual(argv[argv.index("--prompt") + 1], "/goal Do it.")
        self.assertEqual(argv[argv.index("--retry-launch") + 1], OPERATION)
        self.assertEqual(argv[argv.index("--surface") + 1], "terminal")
        self.assertEqual(started, {"dispatch": launch_dispatch("k"), "terminal": "t1"})
        self.assertTrue(launched(started["dispatch"]))

    def test_only_a_definite_refusal_takes_a_new_key(self):
        with self.assertRaises(OrcaError) as caught:
            self.start(Runner(grok(), fail("invalid_argument")))
        self.assertTrue(caught.exception.refused)
        for reply in (fail("agent_session_operation_unknown", retrySafe=True, operationId="x"),
                      fail("agent_session_operation_conflict"),
                      fail("runtime_timeout"), TimeoutError("timed out"), (0, "not json")):
            with self.subTest(reply=reply), self.assertRaises(OrcaError) as caught:
                self.start(Runner(grok(), reply))
            self.assertFalse(caught.exception.refused)

    def test_a_prompt_not_handed_to_the_terminal_frees_a_new_launch_only_once_its_process_is_stopped(self):
        for prompt in ("not-delivered", "unconfirmed", None):
            runner = Runner(grok(), launch(prompt, host="local"), ok({}))
            with self.subTest(prompt=prompt), self.assertRaisesRegex(OrcaError, "it is stopped") as caught:
                self.start(runner)
            self.assertTrue(caught.exception.refused)
            self.assertEqual(runner.calls[2][1:5], ["terminal", "close", "--terminal", "t1"])
        for close in (fail("terminal_stop_unverifiable"), fail("terminal_stop_live"), TimeoutError("timed out")):
            with self.subTest(close=close), self.assertRaisesRegex(OrcaError, "not confirmed") as caught:
                self.start(Runner(grok(), launch("unconfirmed", host="local"), close))
            self.assertFalse(caught.exception.refused)

    def test_an_unverified_close_then_a_stale_handle_keeps_the_operation_until_orca_proves_it_stopped(self):
        stale = fail("terminal_handle_stale")
        covered = {"hostIds": ["local"], "omittedHostIds": []}
        moved = ok({"terminals": [{"handle": "t9", "recordedPaneKey": "p1"}], "truncated": False, "hostScope": covered})
        cases = {
            "pane live under a new handle": (moved, fail("terminal_stop_unverifiable")),
            "truncated list": (ok({"terminals": [], "truncated": True, "hostScope": covered}),),
            "host not covered": (ok({"terminals": [], "truncated": False,
                                     "hostScope": {"hostIds": [], "omittedHostIds": ["local"]}}),),
            "no host scope": (ok({"terminals": [], "truncated": False}),),
        }
        for name, replies in cases.items():
            with self.subTest(name), self.assertRaisesRegex(OrcaError, "not confirmed") as caught:
                self.start(Runner(grok(), launch("unconfirmed", host="local"), stale, *replies))
            self.assertFalse(caught.exception.refused)
        # Orca's launch receipt may name no execution host; when its terminal row names none either, a list covering
        # local alone proves nothing.
        absent = ok({"terminals": [], "truncated": False, "hostScope": covered})
        hostless = ok({"terminals": [{"handle": "t1", "recordedPaneKey": "p1"}], "truncated": False, "hostScope": covered})
        with self.assertRaisesRegex(OrcaError, "not confirmed") as caught:
            self.start(Runner(grok(), launch("unconfirmed"), hostless, stale, absent))
        self.assertFalse(caught.exception.refused)
        unknown_pane = ok({"outcome": {"kind": "terminal", "handle": "t1"}, "prompt": {"outcome": "unconfirmed"}})
        runner = Runner(grok(), unknown_pane, absent, stale)
        with self.assertRaisesRegex(OrcaError, "not confirmed"):
            self.start(runner)
        self.assertEqual(len(runner.calls), 4)  # with no pane to look for, it lists only for the host

    def test_a_stop_is_proved_by_a_covered_absence_or_a_close_through_the_new_handle(self):
        covered = {"hostIds": ["local"], "omittedHostIds": []}
        absent = ok({"terminals": [{"handle": "t2", "recordedPaneKey": "other"}], "truncated": False,
                     "hostScope": covered})
        moved = ok({"terminals": [{"handle": "t9", "recordedPaneKey": "p1"}], "truncated": False, "hostScope": covered})
        for name, receipt, replies in (("verified absence", launch("unconfirmed", host="local"), (absent,)),
                                       ("closed under its new handle", launch("unconfirmed", host="local"),
                                        (moved, ok({})))):
            # The first close's reply was lost after Orca stopped the process; the replay finds the handle stale.
            runner = Runner(grok(), receipt, fail("terminal_handle_stale"), *replies)
            with self.subTest(name), self.assertRaisesRegex(OrcaError, "it is stopped") as caught:
                self.start(runner)
            self.assertTrue(caught.exception.refused)
            self.assertEqual(runner.calls[3][1:5], ["terminal", "list", "--worktree", "path:/w"])

    def test_a_hostless_launch_saves_its_host_before_the_close_so_a_replay_can_prove_the_stop(self):
        # Orca 1.4.291's launch receipt names no execution host; the live terminal's row does.
        covered = {"hostIds": ["local"], "omittedHostIds": []}
        live = ok({"terminals": [{"handle": "t1", "recordedPaneKey": "p1", "executionHostId": "local"}],
                   "truncated": False, "hostScope": covered})
        saved = []
        runner = Runner(grok(), launch("unconfirmed"), live, TimeoutError("timed out"))
        with self.assertRaisesRegex(OrcaError, "not confirmed") as caught:
            self.start(runner, note_host=saved.append)
        self.assertFalse(caught.exception.refused)
        self.assertEqual(saved, ["local"])
        self.assertEqual([argv[1:3] for argv in runner.calls[2:]], [["terminal", "list"], ["terminal", "close"]])
        # The replay gets the same hostless receipt and a gone handle: absence on the saved host proves the stop.
        absent = ok({"terminals": [], "truncated": False, "hostScope": covered})
        runner = Runner(grok(), launch("unconfirmed"), fail("terminal_handle_stale"), absent)
        with self.assertRaisesRegex(OrcaError, "it is stopped") as caught:
            self.start(runner, launch_host="local")
        self.assertTrue(caught.exception.refused)
        self.assertEqual(len(runner.calls), 4)
        # Without the saved host the same replay keeps the operation.
        runner = Runner(grok(), launch("unconfirmed"), absent, fail("terminal_handle_stale"), absent)
        with self.assertRaisesRegex(OrcaError, "not confirmed") as caught:
            self.start(runner)
        self.assertFalse(caught.exception.refused)

    def test_a_chat_launch_has_no_terminal_to_lease(self):
        with self.assertRaisesRegex(OrcaError, "one agent terminal"):
            self.start(Runner(grok(), ok({"outcome": {"kind": "structured", "handle": "c1"}})))

    def test_a_launched_session_stops_by_closing_its_terminal(self):
        runner = Runner(ok({}), ok({}))
        Orca(runner).stop_worker(launch_dispatch("k"), terminal="t1")
        Orca(runner).stop_worker("ctx_1")
        self.assertEqual([argv[1:5] for argv in runner.calls],
                         [["terminal", "close", "--terminal", "t1"], ["orchestration", "worker-stop", "--dispatch", "ctx_1"]])

    def test_a_session_outside_the_run_asks_by_mailing_the_run(self):
        runner = Runner(ok({"messageId": "m1"}), ok({"messageId": "m2"}))
        Orca(runner).ask("t1", "Merge?", "run_1")
        Orca(runner).ask("t1", "Merge?")
        self.assertEqual(runner.calls[0][1:9], ["orchestration", "send", "--to", "run:run_1", "--type", "question",
                                                "--from", "t1"])
        self.assertEqual(runner.calls[1][1:3], ["orchestration", "ask"])
