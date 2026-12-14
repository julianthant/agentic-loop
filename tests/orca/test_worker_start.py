import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from fleet.orca import Orca, OrcaError
from fleet.orca.launch import launch_dispatch, launch_operation, launched
from tests.orca.support import Runner, ok, served_project, target


def active():
    return ok({"codex": {"activeAccountId": "active"}})


def fail(code, **data):
    return 1, json.dumps({"ok": False, "error": {"code": code, "data": data}})

def unobserved_start(dispatch="failed-dispatch", terminal="failed-pane"):
    return 1, json.dumps({"ok": True, "result": {
        "state": "outcome_unknown", "stage": "turn_start_unobserved", "turnStart": "unobserved",
        "lastError": "codex's turn start was not observed", "dispatchId": dispatch,
        "effects": [{"kind": "terminal", "action": "created", "role": "agent", "id": terminal}],
    }})


DISCOVERY_SCREEN = ok({"terminal": {"tail": [
    "Error: account/read failed: workspace routing discovery timed out (code -32603)", "$",
]}})
STOPPED = {"dispatchId": "failed-dispatch", "state": "stopped", "processAction": "closed_agent_terminal"}


class WorkerStartRefusalTest(unittest.TestCase):
    setUp = served_project
    def start(self, runner, **target):
        home = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.object(Path, "home", return_value=Path(home)))
        return Orca(runner, **target).start_worker(
            worktree="/w", agent="codex", model="sol", effort=None, brief="b", title="t",
            request="k", run="run_1", account="active")

    def test_a_worker_start_conflict_is_not_a_refusal(self):
        for code, refused in (("consumer_fenced", True), ("request_mismatch", False)):
            with self.assertRaises(OrcaError) as caught:
                self.start(Runner(active(), fail(code)))
            self.assertIs(caught.exception.refused, refused)
            self.assertEqual((caught.exception.request, caught.exception.code), (None, code))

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

    def test_codex_discovery_timeout_closes_the_shell_before_retrying(self):
        runner = Runner(active(), unobserved_start(), DISCOVERY_SCREEN, target(), ok(STOPPED),
                        ok(READY | {"accountId": "active"}), ok({}))
        with patch("time.sleep") as backoff:
            self.assertEqual(self.start(runner)["terminal"], "worker-pane")
        self.assertEqual([argv[2] for argv in runner.calls],
                         ["list", "worker-start", "read", "worker-show", "close", "worker-start", "rename"])
        self.assertEqual(runner.calls[2][4], "failed-pane")
        self.assertEqual(runner.calls[3][4], "failed-dispatch")
        self.assertEqual(runner.calls[4][4], "failed-pane")
        first, second = runner.calls[1], runner.calls[5]
        request_index = first.index("--retry-request") + 1
        self.assertNotEqual(first[request_index], second[request_index])
        self.assertEqual(first[:request_index] + first[request_index + 1:],
                         second[:request_index] + second[request_index + 1:])
        backoff.assert_called_once_with(2)

    def test_other_unobserved_turns_and_unconfirmed_stops_fail_without_retry(self):
        other_error = ok({"terminal": {"tail": ["Error: account/read failed: unauthorized (code -32603)"]}})
        for replies in [(other_error,), (DISCOVERY_SCREEN, target(), ok(STOPPED | {"state": "stopping"}))]:
            with self.subTest(replies=replies):
                runner = Runner(active(), unobserved_start(), *replies)
                with self.assertRaisesRegex(OrcaError, "turn start was not observed") as caught:
                    self.start(runner)
                self.assertFalse(caught.exception.refused)
                self.assertEqual(sum(argv[2] == "worker-start" for argv in runner.calls), 1)

    def test_a_second_discovery_timeout_is_stopped_without_a_third_start(self):
        runner = Runner(active(), unobserved_start(), DISCOVERY_SCREEN, target(), ok(STOPPED),
                        unobserved_start("second-dispatch", "second-pane"), DISCOVERY_SCREEN, target("second-pane"),
                        ok(STOPPED | {"dispatchId": "second-dispatch"}))
        with patch("time.sleep"), self.assertRaisesRegex(OrcaError, "turn start was not observed"):
            self.start(runner)
        self.assertEqual([argv[4] for argv in runner.calls if argv[2] == "worker-show"],
                         ["failed-dispatch", "second-dispatch"])
        self.assertEqual([a[4] for a in runner.calls if a[2] == "close"], ["failed-pane", "second-pane"])
        self.assertEqual(sum(argv[2] == "worker-start" for argv in runner.calls), 2)

    def test_a_paired_start_replays_the_retry_using_the_run_hosts_stop_receipt(self):
        stop_record = ok({"state": "completed", "method": "orchestration.workerStop", "receipt": STOPPED})
        runner = Runner(active(), unobserved_start(), fail("terminal_handle_stale"), stop_record,
                        ok(READY | {"accountId": "active"}), ok({}))
        with patch("time.sleep"):
            self.assertEqual(self.start(runner, environment="paired", ssh_alias="paired-ssh")["terminal"], "worker-pane")
        self.assertEqual([(argv[2], argv[-2]) for argv in runner.calls[1:]],
                         [("worker-start", "local"), ("read", "paired"), ("request-show", "local"),
                          ("worker-start", "local"), ("rename", "paired")])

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
    setUp = served_project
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
                        target("worker-pane"), ok({"processAction": "closed_agent_terminal"}), ok({}), active())

        def check_deadline(argv, timeout):
            if argv[2] == "worker-start":
                self.assertEqual(int(argv[argv.index("--timeout-ms") + 1]), 120_000)
                self.assertGreater(timeout, 120)
            return runner(argv, timeout)

        with self.assertRaisesRegex(OrcaError, "agent_not_ready") as caught:
            self.start(check_deadline, "codex", account="borrowed")
        self.assertTrue(caught.exception.refused)
        self.assertEqual([argv[2] for argv in runner.calls],
                         ["list", "select", "list", "worker-start", "worker-show", "close", "select", "list"])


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


def grok(account="active"):
    return ok({"grok": {"activeAccountId": account}})


def launch(prompt="handed-to-terminal", host=None):
    outcome = {"kind": "terminal", "handle": "t1", "paneKey": "p1", **({"executionHostId": host} if host else {})}
    return ok({"outcome": outcome, "prompt": {"outcome": prompt}})


def unlisted():
    return ok({"terminals": []})


OPERATION = launch_operation("k", 1765000000000)


class GoalFirstLaunchTest(unittest.TestCase):
    setUp = served_project
    def start(self, runner, *, account="active", **launch_options):
        return Orca(runner).start_worker(
            worktree="/w", agent="grok", model="grok-4.7", effort="xhigh", brief="/goal Do it.", title="t",
            request="k", run="run_1", account=account, goal_first=True, operation=OPERATION, **launch_options)

    def test_system_account_without_a_listing_launches_without_selection(self):
        runner = Runner(active(), launch(), unlisted(), ok({}))
        self.assertEqual(self.start(runner, account="system", reselect=True),
                         {"dispatch": launch_dispatch("k"), "terminal": "t1", "account": "system", "pane": "p1", "execution_host": None})
        self.assertEqual([argv[1:3] for argv in runner.calls],
                         [["account", "list"], ["agent", "launch"], ["terminal", "list"], ["terminal", "rename"]])

    def test_managed_agent_with_no_selection_refuses_a_system_account_start(self):
        runner = Runner(ok({"grok": {"activeAccountId": None}}))
        with self.assertRaisesRegex(OrcaError, "no active account selection"):
            self.start(runner, account="system")
        self.assertEqual([argv[1:3] for argv in runner.calls], [["account", "list"]])

    def test_the_operation_id_matches_orcas_retry_launch_format(self):
        self.assertRegex(OPERATION, r"^\d{13}-[0-9a-f]{32}$")
        self.assertEqual(OPERATION, launch_operation("k", 1765000000000))
        self.assertNotEqual(OPERATION[14:], launch_operation("k2", 1765000000000)[14:])

    def test_the_brief_is_the_launch_prompt_and_the_dispatch_comes_from_the_request(self):
        runner = Runner(grok(), launch(), unlisted(), grok(), ok({}))
        started = self.start(runner)
        argv = runner.calls[1]
        self.assertEqual(argv[1:3], ["agent", "launch"])
        self.assertEqual(argv[argv.index("--prompt") + 1], "/goal Do it.")
        self.assertEqual(argv[argv.index("--retry-launch") + 1], OPERATION)
        self.assertEqual(argv[argv.index("--surface") + 1], "terminal")
        self.assertEqual(started, {"dispatch": launch_dispatch("k"), "terminal": "t1", "account": "active", "pane": "p1", "execution_host": None})
        self.assertTrue(launched(started["dispatch"]))

    def test_a_receipt_without_a_host_records_the_host_the_terminal_list_gives(self):
        listing = ok({"terminals": [{"handle": "t1", "recordedPaneKey": "p1", "executionHostId": "local"},
                                    {"handle": "t2", "executionHostId": "runtime:other"}]})
        runner = Runner(grok(), launch(), listing, grok(), ok({}))
        self.assertEqual(self.start(runner)["execution_host"], "local")
        argv = runner.calls[2]
        self.assertEqual(argv[1:6], ["terminal", "list", "--worktree", "path:/w", "--limit"])

    def test_a_receipt_without_a_host_records_the_host_of_the_launch_request(self):
        runner = Runner(grok(), launch(), grok(), ok({}))
        self.assertEqual(self.start(runner, launch_host="local")["execution_host"], "local")
        self.assertNotIn(["terminal", "list"], [argv[1:3] for argv in runner.calls])

    def test_the_receipt_host_wins_over_the_request_and_the_listing(self):
        runner = Runner(grok(), launch(host="runtime:a"), grok(), ok({}))
        self.assertEqual(self.start(runner, launch_host="local")["execution_host"], "runtime:a")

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

    def test_goal_first_reports_the_account_observed_after_launch(self):
        runner = Runner(grok(), launch(), unlisted(), grok("other"), ok({}))
        self.assertEqual(self.start(runner)["account"], "other")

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
        absent = ok({"terminals": [], "truncated": False, "hostScope": covered})
        hostless = ok({"terminals": [{"handle": "t1", "recordedPaneKey": "p1"}], "truncated": False, "hostScope": covered})
        with self.assertRaisesRegex(OrcaError, "not confirmed") as caught:
            self.start(Runner(grok(), launch("unconfirmed"), hostless, stale, absent))
        self.assertFalse(caught.exception.refused)
        unknown_pane = ok({"outcome": {"kind": "terminal", "handle": "t1"}, "prompt": {"outcome": "unconfirmed"}})
        runner = Runner(grok(), unknown_pane, absent, stale)
        with self.assertRaisesRegex(OrcaError, "not confirmed"):
            self.start(runner)
        self.assertEqual(len(runner.calls), 4)

    def test_a_stop_requires_covered_absence_and_never_follows_a_new_handle(self):
        covered = {"hostIds": ["local"], "omittedHostIds": []}
        absent = ok({"terminals": [{"handle": "t2", "recordedPaneKey": "other"}], "truncated": False,
                     "hostScope": covered})
        moved = ok({"terminals": [{"handle": "t9", "recordedPaneKey": "p1"}], "truncated": False, "hostScope": covered})
        for name, receipt, replies in (("verified absence", launch("unconfirmed", host="local"), (absent,)),
                                       ("moved handle", launch("unconfirmed", host="local"),
                                        (moved, ok({})))):
            runner = Runner(grok(), receipt, fail("terminal_handle_stale"), *replies)
            gone = name == "verified absence"
            with self.subTest(name), self.assertRaisesRegex(OrcaError, "it is stopped" if gone else "not confirmed") as caught:
                self.start(runner)
            self.assertEqual(caught.exception.refused, gone)
            self.assertEqual(len(runner.calls), 4)
            self.assertEqual(runner.calls[3][1:5], ["terminal", "list", "--worktree", "path:/w"])

    def test_a_hostless_launch_saves_its_host_before_the_close_so_a_replay_can_prove_the_stop(self):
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
        absent = ok({"terminals": [], "truncated": False, "hostScope": covered})
        runner = Runner(grok(), launch("unconfirmed"), fail("terminal_handle_stale"), absent)
        with self.assertRaisesRegex(OrcaError, "it is stopped") as caught:
            self.start(runner, launch_host="local")
        self.assertTrue(caught.exception.refused)
        self.assertEqual(len(runner.calls), 4)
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
