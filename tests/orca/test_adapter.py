import json
import unittest
from fcntl import LOCK_EX, LOCK_NB, flock
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from fleet.orca import Orca, OrcaError
from fleet.orca.adapter import retry_id
from tests.orca.support import PairedRunner, Runner, ok

START_RECEIPT = {
    "dispatchId": "ctx_1",
    "effects": [
        {"kind": "terminal", "role": "setup", "id": "term_setup"},
        {"kind": "terminal", "role": "agent", "id": "term_agent"},
    ],
}


def active(agent="codex", account="active"):
    return ok({agent: {"activeAccountId": account}})


class CommandLineTest(unittest.TestCase):
    def setUp(self):
        home = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.object(Path, "home", return_value=Path(home)))

    def test_start_worker_starts_then_titles_the_tab(self):
        runner = Runner(active(), ok(START_RECEIPT), active(), ok({}))
        started = Orca(runner).start_worker(
            worktree="/work/t1", agent="codex", model="sol", effort="medium",
            brief="Do it", title="#4 coder · sol", request="4-coder-1", run="run_1", account="active",
        )
        self.assertEqual(started, {"dispatch": "ctx_1", "terminal": "term_agent", "account": "active",
                                   "pane": None, "execution_host": None})
        self.assertEqual(runner.calls[0], ["orca", "account", "list", "--json"])
        self.assertEqual(runner.calls[1:], [
            ["orca", "orchestration", "worker-start", "--spec", "Do it", "--worktree", "path:/work/t1",
             "--agent", "codex", "--model", "sol", "--effort", "medium", "--retry-request", retry_id("4-coder-1"),
             "--run", "run_1", "--full", "--timeout-ms", "120000", "--json"],
            ["orca", "account", "list", "--json"],
            ["orca", "terminal", "rename", "--terminal", "term_agent", "--title", "#4 coder · sol", "--json"],
        ])

    def test_a_hand_start_names_the_runs_coordinator_terminal(self):
        runner = Runner(active(), ok(START_RECEIPT), active(), ok({}))
        Orca(runner, coordinator="term_loop").start_worker(
            worktree="/w", agent="codex", model="sol", effort=None, brief="b", title="t", request="r",
            run="run_1", account="active")
        start = runner.calls[1]
        self.assertEqual(start[start.index("--from") + 1], "term_loop")

    def test_start_without_effort_leaves_the_flag_out(self):
        runner = Runner(active("antigravity"), ok(START_RECEIPT), active("antigravity"), ok({}))
        Orca(runner).start_worker(worktree="/w", agent="antigravity", model="neon", effort=None,
                                  brief="b", title="t", request="k", run="run_1", account="active")
        self.assertEqual(runner.calls[1], [
            "orca", "orchestration", "worker-start", "--spec", "b", "--worktree", "path:/w",
            "--agent", "antigravity", "--model", "neon", "--retry-request", retry_id("k"),
            "--run", "run_1", "--full", "--json",
        ])

    def test_start_needs_a_request_key(self):
        with self.assertRaises(ValueError):
            Orca(Runner()).start_worker(worktree="/w", agent="a", model="m", effort=None,
                                        brief="b", title="t", request="")

    def test_start_receipt_without_one_agent_terminal_fails(self):
        runner = Runner(active(), ok({"dispatchId": "ctx_1", "effects": []}))
        with self.assertRaisesRegex(OrcaError, "receipt lacks"):
            Orca(runner).start_worker(worktree="/w", agent="codex", model="sol", effort=None,
                                      brief="b", title="t", request="k", run="run_1", account="active")

    def test_start_verifies_and_restores_the_selected_account_under_one_lock(self):
        def selected(account):
            return ok({"codex": {"activeAccountId": account}})

        for observed in ("target", "unexpected"):
            with self.subTest(observed=observed), TemporaryDirectory() as folder:
                replies = [selected("previous"), ok({}), selected(observed)]
                if observed == "target":
                    replies += [ok(START_RECEIPT), selected("target")]
                replies += [ok({}), selected("previous")]
                if observed == "target":
                    replies.append(ok({}))
                runner = Runner(*replies)
                lock_file = Path(folder) / ".local/state/agentic-loop/account-launch.lock"

                def checked(argv, timeout):
                    if argv[1:3] != ["terminal", "rename"]:
                        with lock_file.open() as other, self.assertRaises(BlockingIOError):
                            flock(other, LOCK_EX | LOCK_NB)
                    return runner(argv, timeout)

                start = dict(worktree="/work/t1", agent="codex", model="sol", effort="medium",
                             brief="Do it", title="Coder", request="start-1", run="run_1", account="target")
                with patch.object(Path, "home", return_value=Path(folder)):
                    if observed == "target":
                        Orca(checked).start_worker(**start)
                    else:
                        with self.assertRaisesRegex(OrcaError, "account selection"):
                            Orca(checked).start_worker(**start)
                self.assertEqual([argv[2] for argv in runner.calls], [
                    "list", "select", "list", *(("worker-start", "list") if observed == "target" else ()),
                    "select", "list", *(("rename",) if observed == "target" else ()),
                ])
                selections = [argv[argv.index("--account") + 1] for argv in runner.calls if argv[2] == "select"]
                self.assertEqual(selections, ["target", "previous"])

    def test_start_without_a_bound_run_refuses_before_calling_orca(self):
        runner = Runner(ok(START_RECEIPT), ok({}))
        with self.assertRaisesRegex(OrcaError, "Run"):
            Orca(runner).start_worker(worktree="/w", agent="codex", model="sol", effort=None,
                                      brief="b", title="t", request="k")
        self.assertEqual(runner.calls, [])

    def test_remote_start_borrows_the_remote_account_and_keeps_the_coordinator_run(self):
        runner = PairedRunner(active(account="previous"), ok({}), active(account="target"),
                              ok(START_RECEIPT), active(account="target"), ok({}), active(account="previous"), ok({}))
        state = Path.home() / ".local/state/agentic-loop"

        def checked(argv, timeout):
            if argv[1:3] != ["terminal", "rename"]:
                [lock] = state.glob("*.lock")
                self.assertNotEqual(lock.name, "account-launch.lock")
                with lock.open() as other, self.assertRaises(BlockingIOError):
                    flock(other, LOCK_EX | LOCK_NB)
            return runner(argv, timeout)

        Orca(checked, environment="paired-host").start_worker(
            worktree="/work/t1", agent="codex", model="sol", effort=None,
            brief="Do it", title="Coder", request="remote-1", run="run_1", account="target",
        )
        listing = ["orca", "account", "list", "--json"]
        self.assertEqual(runner.commands, [
            listing, ["orca", "account", "select", "--agent", "codex", "--account", "target", "--json"],
            listing, listing, ["orca", "account", "select", "--agent", "codex", "--account", "previous", "--json"],
            listing,
        ])
        self.assertEqual([argv[1:3] for argv in runner.runner.calls], [
            ["account", "list"], ["account", "select"], ["account", "list"],
            ["orchestration", "worker-start"], ["account", "list"], ["account", "select"], ["account", "list"],
            ["terminal", "rename"],
        ])
        for command in runner.calls:
            if command[1:3] != ["orchestration", "worker-start"]:
                self.assertEqual(command[-3:], ["--environment", "paired-host", "--json"])
        [start, rename] = [argv for argv in runner.calls if argv[2] in ("worker-start", "rename")]
        self.assertEqual(start, [
            "orca", "orchestration", "worker-start", "--spec", "Do it", "--worktree", "path:/work/t1",
            "--agent", "codex", "--model", "sol", "--retry-request", retry_id("remote-1"),
            "--run", "run_1", "--full", "--timeout-ms", "120000", "--on", "paired-host", "--environment", "local", "--json",
        ])
        self.assertEqual(rename[-3:], ["--environment", "paired-host", "--json"])

    def test_remote_corrupt_receipt_prevents_worker_start_and_closes_terminal(self):
        runner = PairedRunner(active(), corrupt=True)
        with self.assertRaisesRegex(OrcaError, "incomplete command output"):
            Orca(runner, environment="paired-host").start_worker(
                worktree="/work/t1", agent="codex", model="sol", effort=None,
                brief="Do it", title="Coder", request="remote-1", run="run_1", account="target",
            )
        self.assertEqual([argv[1:3] for argv in runner.calls], [
            ["repo", "list"], ["terminal", "create"], ["terminal", "read"], ["terminal", "close"],
        ])

    def test_remote_ping_checks_the_paired_account_path(self):
        runner = PairedRunner(ok({"runtime": {"reachable": True}}), active())
        self.assertEqual(Orca(runner, environment="paired-host").ping(), {"runtime": {"reachable": True}})
        self.assertEqual(runner.commands, [["orca", "account", "list", "--json"]])

    def test_explicit_ssh_alias_is_used_only_for_the_account_command(self):
        runner = Runner(active())
        Orca(runner, environment="paired-host", ssh_alias="ssh-target").call("account", "list")
        self.assertEqual(runner.calls, [[
            "ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "--", "ssh-target",
            "orca account list --json",
        ]])

    def test_remote_ssh_failure_prevents_worker_start_on_an_explicit_ssh_route(self):
        runner = Runner((255, ""))
        with self.assertRaisesRegex(OrcaError, "SSH could not reach"):
            Orca(runner, environment="paired-host", ssh_alias="ssh-target").start_worker(
                worktree="/work/t1", agent="codex", model="sol", effort=None,
                brief="Do it", title="Coder", request="remote-1", run="run_1", account="target",
            )
        self.assertEqual([command[0] for command in runner.calls], ["ssh"])

    def test_send_text_submits_it(self):
        runner = Runner(ok({}))
        Orca(runner).send_text("term_1", "Update your lease.")
        self.assertEqual(runner.calls, [
            ["orca", "terminal", "send", "--terminal", "term_1", "--text", "Update your lease.", "--enter", "--json"],
        ])

    def test_list_workers_follows_every_page(self):
        runner = Runner(ok({"workers": [{"dispatchId": "ctx_1"}], "nextCursor": "c2"}),
                        ok({"workers": [{"dispatchId": "ctx_2"}]}))
        workers = Orca(runner).list_workers("run_1")
        self.assertEqual([w["dispatchId"] for w in workers], ["ctx_1", "ctx_2"])
        self.assertEqual(runner.calls, [
            ["orca", "orchestration", "worker-list", "--run", "run_1", "--limit", "100", "--json"],
            ["orca", "orchestration", "worker-list", "--run", "run_1", "--limit", "100", "--cursor", "c2", "--json"],
        ])

    def test_stop_worker(self):
        runner = Runner(ok({"processAction": "closed_agent_terminal"}))
        self.assertEqual(Orca(runner).stop_worker("ctx_1", terminal="term_1"), {"processAction": "closed_agent_terminal"})
        self.assertEqual(runner.calls, [["orca", "orchestration", "worker-stop", "--dispatch", "ctx_1", "--json"]])

    def test_stop_worker_closes_the_recorded_terminal_if_the_dispatch_stop_did_not(self):
        runner = Runner(ok({}), ok({}))
        Orca(runner).stop_worker("ctx_1", terminal="term_1")
        self.assertEqual(runner.calls, [
            ["orca", "orchestration", "worker-stop", "--dispatch", "ctx_1", "--json"],
            ["orca", "terminal", "close", "--terminal", "term_1", "--json"],
        ])

    def test_close_terminal_uses_the_recorded_host_and_tolerates_an_already_closed_terminal(self):
        runner = Runner(ok({}), (1, json.dumps({"ok": False, "error": {"code": "terminal_handle_stale"}})))
        orca = Orca(runner, environment="paired")
        orca.close_terminal("term_1")
        orca.close_terminal("term_1")
        self.assertEqual(runner.calls, [
            ["orca", "terminal", "close", "--terminal", "term_1", "--environment", "paired", "--json"],
        ] * 2)

    def test_rename_tab(self):
        runner = Runner(ok({}))
        Orca(runner).rename_tab("term_1", "fleet loop")
        self.assertEqual(runner.calls, [["orca", "terminal", "rename", "--terminal", "term_1", "--title", "fleet loop", "--json"]])

    def test_read_tail_reads_the_rendered_screen(self):
        runner = Runner(ok({"terminal": {"tail": ["a", "b"]}}))
        self.assertEqual(Orca(runner).read_tail("term_1", lines=40), ["a", "b"])
        self.assertEqual(runner.calls, [
            ["orca", "terminal", "read", "--terminal", "term_1", "--screen", "--limit", "40", "--json"],
        ])

    def test_open_terminal_returns_its_handle(self):
        runner = Runner(ok({"terminal": {"handle": "term_9"}}))
        handle = Orca(runner).open_terminal(worktree="/repo", title="fleet loop", command="fleet loop")
        self.assertEqual(handle, "term_9")
        self.assertEqual(runner.calls, [
            ["orca", "terminal", "create", "--worktree", "path:/repo", "--title", "fleet loop",
             "--command", "fleet loop", "--json"],
        ])

    def test_environment_and_command_reach_every_call(self):
        runner = Runner(ok({}))
        Orca(runner, command="/opt/orca", environment="host2").rename_tab("term_1", "x")
        self.assertEqual(runner.calls[0][0], "/opt/orca")
        self.assertEqual(runner.calls[0][-3:], ["--environment", "host2", "--json"])

    def test_mail_commands_carry_their_request_keys(self):
        runner = Runner(ok({"messages": [{"id": "m1"}]}), ok({"messageId": "m2"}), ok({"messageId": "m3"}))
        orca = Orca(runner)
        self.assertEqual(orca.read_mail(request="k0"), [{"id": "m1"}])
        self.assertEqual(orca.send_mail(to="term_o", kind="question", subject="S", body="B", request="k1"), "m2")
        orca.reply("m1", "Yes", request="k2")
        self.assertEqual(runner.calls, [
            ["orca", "orchestration", "check", "--full", "--retry-request", retry_id("k0"), "--json"],
            ["orca", "orchestration", "send", "--to", "term_o", "--type", "question", "--subject", "S",
             "--body", "B", "--retry-request", retry_id("k1"), "--json"],
            ["orca", "orchestration", "reply", "--id", "m1", "--body", "Yes", "--retry-request", retry_id("k2"), "--json"],
        ])

    def test_retry_ids_are_stable_uuids(self):
        self.assertEqual(retry_id("k1"), retry_id("k1"))
        self.assertNotEqual(retry_id("k1"), retry_id("k2"))
        self.assertRegex(retry_id("k1"), r"^[0-9a-f]{8}-[0-9a-f]{4}-5[0-9a-f]{3}-[0-9a-f]{4}-[0-9a-f]{12}$")

    def test_every_retry_request_is_a_uuid(self):
        uuid = r"^[0-9a-f]{8}-[0-9a-f]{4}-5[0-9a-f]{3}-[0-9a-f]{4}-[0-9a-f]{12}$"
        runner = Runner(active(), ok(START_RECEIPT), active(), ok({}), ok({"messageId": "m"}), ok({}),
                        fail("selector_not_found"), ok({}), ok({"worktree": {"path": "/wt/a"}}))
        orca = Orca(runner)
        orca.start_worker(worktree="/w", agent="codex", model="sol", effort=None, brief="b", title="t",
                          request="4-coder-1", run="run_1", account="active")
        orca.send_mail(to="t", kind="question", subject="s", body="b", request="4-mail")
        orca.reply("m1", "b", request="4-reply")
        orca.ensure_worktree(repo="/repo", branch="task/a", base="main")
        keys = [argv[argv.index("--retry-request") + 1] for argv in runner.calls if "--retry-request" in argv]
        self.assertEqual(len(keys), 3)
        for key in keys:
            self.assertRegex(key, uuid)
    def test_find_tab_reads_tab_titles_and_needs_exactly_one(self):
        def layouts(*titles):
            tabs = [{"title": title, "panes": {"type": "split", "children": [
                {"type": "terminal", "handle": f"term_{index}", "title": "shell title"}]}}
                for index, title in enumerate(titles)]
            return ok({"terminals": [], "visualLayouts": [{"root": {"type": "group", "tabs": tabs}}]})
        runner = Runner(layouts("other", "orchestrator"))
        self.assertEqual(Orca(runner).find_tab("orchestrator"), "term_1")
        self.assertEqual(runner.calls[0][2:], ["list", "--limit", "1000", "--include-visual-layouts", "--json"])
        self.assertIsNone(Orca(Runner(layouts("orchestrator", "orchestrator"))).find_tab("orchestrator"))
        self.assertIsNone(Orca(Runner(layouts("other"))).find_tab("orchestrator"))
        with self.assertRaises(OrcaError):
            Orca(Runner(ok({"truncated": True}))).find_tab("orchestrator")

    def test_ping_uses_a_short_timeout(self):
        timeouts = []
        runner = Runner(ok({}))
        Orca(lambda argv, timeout: (timeouts.append(timeout), runner(argv, timeout))[1]).ping(timeout=5)
        self.assertEqual((runner.calls[0], timeouts), (["orca", "status", "--json"], [5]))


def fail(code, **data):
    return 1, json.dumps({"ok": False, "error": {"code": code, "data": data}})


CREATE = ["orca", "worktree", "create", "--repo", "path:/repo", "--name", "task/a", "--branch", "task/a",
          "--base-branch", "main", "--no-parent", "--setup", "skip"]
SHOW = ["orca", "worktree", "show", "--worktree", "branch:task/a", "--json"]


class WorktreeTest(unittest.TestCase):
    def ensure(self, runner):
        return Orca(runner).ensure_worktree(repo="/repo", branch="task/a", base="main")

    def test_an_existing_worktree_is_returned_and_never_recreated(self):
        runner = Runner(ok({"worktree": {"path": "/wt/a", "isMainWorktree": False}}))
        self.assertEqual(self.ensure(runner), "/wt/a")
        self.assertEqual(runner.calls, [SHOW])

    def test_a_missing_worktree_is_created_once_from_base(self):
        runner = Runner(fail("selector_not_found"), ok({}), ok({"worktree": {"path": "/wt/a"}}))
        self.assertEqual(self.ensure(runner), "/wt/a")
        # Orca refuses a retry request it never issued, so a first create carries none.
        self.assertEqual(runner.calls[1], [*CREATE, "--json"])

    def test_a_create_with_an_unknown_outcome_is_joined_by_the_request_orca_named(self):
        runner = Runner(fail("selector_not_found"), fail("runtime_timeout", requestId="orca-request", retrySafe=True), ok({}),
                        ok({"worktree": {"path": "/wt/a"}}))
        self.assertEqual(self.ensure(runner), "/wt/a")
        self.assertEqual(runner.calls[2], [*CREATE, "--retry-request", "orca-request", "--json"])

    def test_a_request_orca_no_longer_replays_creates_nothing_more(self):
        runner = Runner(fail("selector_not_found"), fail("runtime_timeout", requestId="orca-request", retrySafe=True),
                        fail("retry_not_replayable"), ok({"worktree": {"path": "/wt/a"}}))
        self.assertEqual(self.ensure(runner), "/wt/a")
        self.assertEqual(len(runner.calls), 4)

    def test_a_refused_create_is_not_retried(self):
        runner = Runner(fail("selector_not_found"), fail("invalid_argument", requestId="orca-request"))
        with self.assertRaises(OrcaError):
            self.ensure(runner)
        self.assertEqual(len(runner.calls), 2)

    def test_relative_checkout_is_resolved_on_the_paired_host_before_creation(self):
        runner = PairedRunner(fail("selector_not_found"), (0, "/checkouts/projects/app\n"), ok({}),
                              ok({"worktree": {"path": "/wt/a"}}))
        orca = Orca(runner, environment="paired-host")
        self.assertEqual(orca.ensure_worktree(repo="projects/app", branch="task/a", base="main"), "/wt/a")
        [create] = [argv for argv in runner.calls if argv[1:3] == ["worktree", "create"]]
        self.assertEqual(create[create.index("--repo") + 1], "path:/checkouts/projects/app")
        self.assertEqual(create[-3:], ["--environment", "paired-host", "--json"])

    def test_other_show_failures_create_nothing(self):
        runner = Runner(fail("runtime_timeout"))
        with self.assertRaises(OrcaError):
            self.ensure(runner)
        self.assertEqual(runner.calls, [SHOW])

    def test_the_main_checkout_is_never_a_ticket_worktree(self):
        with self.assertRaises(OrcaError):
            self.ensure(Runner(ok({"worktree": {"path": "/repo", "isMainWorktree": True}})))


class ResultTest(unittest.TestCase):
    def assert_fails(self, reply):
        with self.assertRaises(OrcaError):
            Orca(Runner(reply)).stop_worker("ctx_1")

    def test_nonzero_exit_fails_even_with_ok_json(self):
        self.assert_fails((1, json.dumps({"ok": True, "result": {}})))

    def test_ok_must_be_literally_true(self):
        for value in (False, "true", 1, None):
            with self.subTest(ok=value):
                self.assert_fails((0, json.dumps({"ok": value, "result": {}})))

    def test_bad_json_fails(self):
        self.assert_fails((0, "not json"))
        self.assert_fails((0, "[]"))

    def test_timeout_fails(self):
        self.assert_fails(TimeoutError("timed out after 1 s"))

    def test_missing_command_fails(self):
        self.assert_fails(FileNotFoundError("orca"))

    def test_error_text_reaches_the_caller(self):
        with self.assertRaisesRegex(OrcaError, "no such dispatch"):
            Orca(Runner((1, json.dumps({"ok": False, "error": {"message": "no such dispatch"}})))).stop_worker("x")


if __name__ == "__main__":
    unittest.main()
