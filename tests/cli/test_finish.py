import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from email.message import Message
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qsl, urlsplit

from fleet.cli import main
from fleet.github.client import GitHubError
from fleet.orca import Orca
from fleet.orca.adapter import retry_id
from tests.cli.test_review import lease_row
from tests.orca.support import served_project
from tests.config import write_workflows

REPO = "team/project"
SESSION = {"FLEET_REPO": REPO, "FLEET_ISSUE": "15", "FLEET_DISPATCH_ID": "ctx_one",
           "ORCA_TERMINAL_HANDLE": "pane-one", "FLEET_API_URL": "http://tracking.test"}
HEAD = "a" * 40


def pull(merged=True, sha=HEAD):
    return {"number": 40, "state": "closed", "merged_at": "2026-12-05T10:00:00Z" if merged else None,
            "merge_commit_sha": "m" * 40 if merged else None,
            "head": {"ref": "task/cli/finish", "sha": sha, "repo": {"full_name": REPO}}}


class FakeTracking:
    """Answers tracking API requests in place of urlopen, keeping one lease and one card."""

    def __init__(self, pull=None, heads=None, fail=None, dispatch="ctx_one", state="open"):
        self.states = {15: state}
        self.titles = {}
        self.fail_lookup = None
        self.rows = {}
        self.snapshots = []
        self.other_leases = []
        self.pull = pull or {}
        self.dispatch = dispatch
        self.heads = heads or {}
        self.fail = fail
        self.lease = True
        self.card = {"status": "In Progress", "stage": "Merging", "agent": "codex/sol/medium", "step": "Merging"}
        self.writes = []
        self.spawned = []
        self.advisor = None

    def __call__(self, request, timeout):
        route = request.full_url.split("/api/")[1].split("?")[0]
        body = json.loads(request.data) if request.data else None
        if body is not None:
            if route == self.fail:
                self.fail = None
                raise OSError("connection reset")
            self.writes.append((route, body))
            if route == "leases":
                if body["role"] == "coder":
                    self.lease = False
                elif body["action"] == "stage":
                    self.advisor["stage"] = body["stage"]
                else:
                    self.advisor = None
            else:
                self.card[body["field"]] = body["value"]
            return reply(None)
        leases = [{"issue": 15, "role": "coder", "session": {"host": "host-one", "dispatch": self.dispatch, "terminal": "pane-one"},
                   "spawned": self.spawned}] if self.lease else []
        if self.advisor:
            leases.append(self.advisor)
        if route == "leases":
            return reply(leases + self.other_leases)
        query = dict(parse_qsl(urlsplit(request.full_url).query))
        if route == "issue-lookup":
            if self.fail_lookup is not None and query.get("prefix") == self.fail_lookup:
                raise OSError("connection reset")
            if "number" in query:
                number = int(query["number"])
                return reply({"number": number, "state": self.states.get(number, "open")})
            return reply([{"number": number, "title": title, "state": self.states.get(number, "open")}
                          for number, title in self.titles.items() if title.startswith(query["prefix"])])
        if route == "issues" and "number" not in query:
            rows = [{"number": number, "state": state, "body": "", "leases": []} | self.rows.get(number, {})
                    for number, state in self.states.items()]
            sample = {"data": rows, "stale": False, "age_seconds": 0, "duration_seconds": 0}
            return reply(sample | (self.snapshots.pop(0) if self.snapshots else {}))
        number = int(query.get("number", 15))
        issue = {"number": number, "state": self.states.get(number, "open"), "pull_request": self.pull, "leases": leases}
        data = {"issues": issue,
                "pulls": {"40": self.pull} if self.pull.get("head") else {}, "heads": self.heads}[route]
        return reply({"data": data, "stale": False})


def reply(body):
    return io.BytesIO(json.dumps(body).encode())


class FakeOrcaCli:
    """Answers orca commands by verb and records each command line."""

    def __init__(self, worktrees=(), refuse_rm=None, terminal_open=0, closed_record=False, refuse_stop=False):
        self.worktrees = list(worktrees)
        self.refuse_rm = refuse_rm
        self.terminal_open = terminal_open
        self.closed_record = closed_record
        self.refuse_stop = refuse_stop
        self.calls = []

    def __call__(self, argv, timeout):
        self.calls.append(argv)
        verb = " ".join(argv[1:3])
        if verb == "worktree list":
            return ok({"worktrees": self.worktrees, "truncated": False})
        if verb == "orchestration worker-show":
            return ok({"worker": {"agentTerminalHandle": "pane-advisor"}})
        if verb == "terminal close" and self.refuse_stop:
            self.refuse_stop = False
            return 1, json.dumps({"ok": False, "error": {"code": "runtime_unavailable"}})
        if verb == "worktree show":
            path = argv[argv.index("--worktree") + 1].removeprefix("path:")
            row = next((entry for entry in self.worktrees if entry["path"] == path), None)
            if row:
                return ok({"worktree": row})
            return 1, json.dumps({"ok": False, "error": {"code": "selector_not_found"}})
        if verb == "worktree rm":
            if self.refuse_rm:
                return 1, json.dumps({"ok": False, "error": {"code": "git_failed", "message": self.refuse_rm}})
            path = argv[argv.index("--worktree") + 1].removeprefix("path:")
            self.worktrees = [row for row in self.worktrees if row["path"] != path]
        if verb == "terminal show":
            if self.terminal_open:
                self.terminal_open -= 1
                return ok({"terminal": {"connected": True, "orphaned": True}})
            if self.closed_record:
                return ok({"terminal": {"connected": False, "orphaned": True}})
            return 1, json.dumps({"ok": False, "error": {"code": "terminal_handle_stale"}})
        return ok({})

    def verbs(self):
        return [" ".join(argv[1:3]) for argv in self.calls]


def ok(result):
    return 0, json.dumps({"ok": True, "result": result})


def worktree(path, branch="task/cli/finish", head=HEAD, main=False):
    return {"path": path, "branch": f"refs/heads/{branch}", "head": head, "isMainWorktree": main,
            "projectId": f"github:{REPO}"}


def checkout():
    return [worktree("/checkouts/project", "main", "b" * 40, main=True), worktree("/checkouts/project-wt/finish")]


class FakeGitHub:
    def __init__(self, fail=None):
        self.deleted = []
        self.fail = fail

    def delete_branch(self, repo, branch, project_root):
        if self.fail:
            raise GitHubError(self.fail)
        self.deleted.append((repo, branch, str(project_root)))
        return True


def invoke(module, tracking, orca, *args, github=None, **env):
    out, err = io.StringIO(), io.StringIO()
    with (patch.dict(os.environ, SESSION | env, clear=True), patch("fleet.cli.track.urlopen", tracking),
          patch("fleet.cli.finish.GitHub", lambda: github or FakeGitHub()),
          patch(f"fleet.cli.{module}.Orca", lambda timeout: Orca(orca, timeout=timeout)),
          redirect_stdout(out), redirect_stderr(err)):
        code = main([module.replace("_", "-"), *args])
    return code, out.getvalue(), err.getvalue()


class FinishCommandTest(unittest.TestCase):
    def setUp(self):
        served_project(self)

    def finish(self, tracking, orca, *args):
        return invoke("finish", tracking, orca, *args)

    def test_an_unmerged_pull_request_is_refused_and_nothing_changes(self):
        tracking, orca = FakeTracking(pull(merged=False)), FakeOrcaCli(checkout())
        code, _, err = self.finish(tracking, orca)
        self.assertEqual(code, 1)
        self.assertIn("no merged pull request; nothing changed", err)
        self.assertEqual((tracking.writes, orca.calls), ([], []))

    def test_a_merged_ticket_is_closed_reported_once_and_its_worktree_removed_after_the_session(self):
        tracking, orca = FakeTracking(pull()), FakeOrcaCli(checkout())
        code, out, err = self.finish(tracking, orca, "--task-id", "task_one")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(tracking.writes[0], ("leases", {"action": "delete", "role": "coder",
                                                         "dispatch": "ctx_one", "terminal": "pane-one",
                                                         "log": {"kind": "ended", "text": "finished"}}))
        self.assertEqual(tracking.card, {"status": "Done", "stage": None, "agent": None, "step": None})
        self.assertEqual(orca.verbs(),
                         ["worktree list", "orchestration send", "worktree list", "terminal create", "terminal close"])
        send = orca.calls[1]
        for flag, value in (("--type", "worker_done"), ("--outcome", "succeeded"), ("--dispatch-id", "ctx_one"),
                            ("--task-id", "task_one"), ("--retry-request", retry_id(f"fleet-finish:{REPO}#15:ctx_one"))):
            self.assertEqual(send[send.index(flag) + 1], value)
        create = orca.calls[3]
        self.assertEqual(create[create.index("--worktree") + 1], "path:/checkouts/project")
        self.assertIn("--keep-open", create)
        command = create[create.index("--command") + 1]
        self.assertIn("cleanup --repo team/project --branch task/cli/finish --act --after pane-one", command)
        self.assertIn("removed once this session ends", out)

    def test_a_launched_session_sends_no_report_and_closes_its_own_terminal_last(self):
        tracking, orca = FakeTracking(pull(), dispatch="launch-one"), FakeOrcaCli(checkout())
        code, out, err = invoke("finish", tracking, orca, FLEET_DISPATCH_ID="launch-one")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(tracking.writes[0][1]["dispatch"], "launch-one")
        self.assertNotIn("orchestration send", orca.verbs())
        self.assertEqual(orca.verbs()[-1], "terminal close")
        self.assertEqual(orca.calls[-1][orca.calls[-1].index("--terminal") + 1], "pane-one")
        self.assertIn("removed once this session ends", out)

    def test_a_stale_issue_list_stops_finish_before_any_deletion(self):
        self.work_dir_finish(stale=True, expect=1)

    def test_a_project_with_a_work_dir_loses_the_tickets_material(self):
        self.work_dir_finish(stale=False, expect=0)

    def work_dir_finish(self, *, stale, expect):
        tracking = FakeTracking(pull())
        original = tracking.__call__

        def answer(request, timeout):
            if "/api/issues?" in request.full_url and "number=" not in request.full_url:
                return reply({"data": [{"number": 15, "state": "open", "title": "cli / finish: x"}], "stale": stale})
            if "/api/issues?" in request.full_url and not request.data:
                return reply({"data": {"number": 15, "title": "cli / finish: x", "pull_request": pull()}, "stale": False})
            return original(request, timeout)

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            text = (Path(__file__).resolve().parents[2] / "fleet.toml").read_text()
            write_workflows(root, "ci.yml")
            (root / "fleet.toml").write_text('work_dir = ".work"\n' + text)
            for name in ("roadmap/tickets/15/progress.md", ".work/evidence/cli/finish/a.png", ".work/specs/cli.md"):
                (root / name).parent.mkdir(parents=True, exist_ok=True)
                (root / name).write_text("x")
            code, _, err = invoke("finish", answer, FakeOrcaCli(checkout()), FLEET_PROJECT=folder)
            self.assertEqual(code, expect)
            files = sorted(path.name for path in root.rglob("*") if path.is_file())
            self.assertEqual(files, ["ci.yml", "fleet.toml"] if not expect else [
                "a.png", "ci.yml", "cli.md", "fleet.toml", "progress.md"])

    def test_a_rerun_after_a_partial_finish_completes_it(self):
        tracking, orca = FakeTracking(pull(), fail="cards"), FakeOrcaCli(checkout())
        self.assertEqual(self.finish(tracking, orca)[0], 1)
        self.assertNotIn("orchestration send", orca.verbs())
        self.assertEqual(self.finish(tracking, orca)[0], 0)
        self.assertEqual(tracking.card, {"status": "Done", "stage": None, "agent": None, "step": None})
        self.assertFalse(tracking.lease)
        self.assertEqual(orca.verbs().count("orchestration send"), 1)
        self.assertEqual(orca.verbs()[-2:], ["terminal create", "terminal close"])

    def test_finish_closes_live_and_done_spawned_terminals_before_reporting_and_closing_its_own(self):
        tracking, orca = FakeTracking(pull()), FakeOrcaCli()
        tracking.spawned = [
            {"host": "host-one", "terminal": "pane-done", "done": True},
            {"host": "host-one", "terminal": "pane-live", "done": False},
        ]
        self.assertEqual(self.finish(tracking, orca)[0], 0)
        self.assertEqual(orca.verbs(),
                         ["worktree list", "terminal close", "terminal close", "orchestration send", "terminal close"])
        closed = [argv[4] for argv in orca.calls if argv[1:3] == ["terminal", "close"]]
        self.assertEqual(closed, ["pane-done", "pane-live", "pane-one"])

    def test_finish_retries_advisor_cleanup_before_releasing_the_coder(self):
        tracking, orca = FakeTracking(pull()), FakeOrcaCli(refuse_stop=True)
        advisor = {"dispatch": "ctx_advisor", "terminal": "pane-advisor", "host": "host-one",
                   "account": "test-account", "route": "claude/opus/medium", "tier": "hard"}
        tracking.advisor = lease_row("advisor", advisor, commit=HEAD) | {"stage": "Advising", "age_seconds": 0}
        code, _, err = self.finish(tracking, orca)
        self.assertEqual(code, 1)
        self.assertIn("runtime_unavailable", err)
        self.assertTrue(tracking.lease)
        self.assertEqual(tracking.advisor["stage"], "Releasing")
        self.assertEqual(self.finish(tracking, orca)[0], 0)
        self.assertIsNone(tracking.advisor)
        self.assertFalse(tracking.lease)
        self.assertEqual(orca.verbs().count("orchestration worker-show"), 2)
        self.assertNotIn("orchestration worker-stop", orca.verbs())
        self.assertEqual(sum(a[2:5] == ["close", "--terminal", "pane-advisor"] for a in orca.calls), 2)
        self.assertEqual(orca.verbs().count("orchestration send"), 1)

    def test_close_spawned_uses_the_coders_recorded_terminals_and_checks_ownership(self):
        tracking, orca = FakeTracking(), FakeOrcaCli()
        tracking.spawned = [
            {"host": "host-one", "terminal": "pane-done", "done": True},
            {"host": "host-one", "terminal": "pane-live", "done": False},
        ]
        self.assertEqual(invoke("close_spawned", tracking, orca, "15", FLEET_DISPATCH_ID="ctx_other")[0], 1)
        self.assertEqual(orca.calls, [])
        self.assertEqual(invoke("close_spawned", tracking, orca, "15")[0], 0)
        self.assertEqual(invoke("close_spawned", tracking, orca, "15", "--all")[0], 0)
        self.assertEqual([argv[4] for argv in orca.calls], ["pane-done", "pane-done", "pane-live"])

    def test_the_remote_task_branch_is_deleted_only_while_it_holds_the_merged_head(self):
        github = FakeGitHub()
        tracking = FakeTracking(pull(), heads={"task/cli/finish": HEAD})
        code, out, _ = invoke("finish", tracking, FakeOrcaCli(checkout()), github=github, FLEET_PROJECT="/checkouts/project")
        self.assertEqual(code, 0)
        self.assertEqual(github.deleted, [(REPO, "task/cli/finish", "/checkouts/project")])
        self.assertIn("remote branch task/cli/finish deleted", out)
        for heads in ({}, {"task/cli/finish": "d" * 40}):
            with self.subTest(heads=heads):
                github = FakeGitHub()
                code, out, _ = invoke("finish", FakeTracking(pull(), heads=heads), FakeOrcaCli(checkout()), github=github)
                self.assertEqual((code, github.deleted), (0, []))
        self.assertIn("remote branch task/cli/finish kept: its head is not the merged head", out)

    def test_a_failed_branch_delete_sends_no_report_and_a_rerun_finishes(self):
        tracking, orca = FakeTracking(pull(), heads={"task/cli/finish": HEAD}), FakeOrcaCli(checkout())
        code, _, err = invoke("finish", tracking, orca, github=FakeGitHub(fail="Forbidden"))
        self.assertEqual(code, 1)
        self.assertIn("Forbidden", err)
        self.assertNotIn("orchestration send", orca.verbs())
        self.assertEqual(self.finish(tracking, orca)[0], 0)
        self.assertEqual(orca.verbs().count("orchestration send"), 1)

    def test_an_unpublished_branch_head_is_kept_and_reported(self):
        tracking = FakeTracking(pull(sha="c" * 40), heads={"task/cli/finish": "c" * 40})
        orca = FakeOrcaCli(checkout())
        code, out, _ = self.finish(tracking, orca)
        self.assertEqual(code, 1)
        self.assertIn("kept /checkouts/project-wt/finish: head aaaaaaa is not on GitHub", out)
        send = orca.calls[1]
        self.assertIn("is not on GitHub", send[send.index("--body") + 1])
        self.assertNotIn("terminal create", orca.verbs())
        self.assertEqual(tracking.card["status"], "Done")

    def test_progress_and_handoff_files_stay_in_place(self):
        with tempfile.TemporaryDirectory() as root:
            ticket = Path(root, "roadmap", "tickets", "15")
            ticket.mkdir(parents=True)
            for name in ("progress.md", "handoff.md"):
                (ticket / name).write_text("notes\n", encoding="utf-8")
            orca = FakeOrcaCli([worktree(root, "main", "b" * 40, main=True), worktree(f"{root}-wt/finish")])
            self.assertEqual(self.finish(FakeTracking(pull()), orca)[0], 0)
            self.assertEqual(invoke("cleanup", FakeTracking(pull()), orca, "--act")[0], 0)
            self.assertEqual(sorted(path.name for path in ticket.iterdir()), ["handoff.md", "progress.md"])
            removed = [argv[argv.index("--worktree") + 1] for argv in orca.calls if argv[1:3] == ["worktree", "rm"]]
            self.assertEqual(removed, [f"path:{root}-wt/finish"])

    def test_a_session_that_does_not_own_the_lease_leaves_the_card_alone(self):
        for deleting in (False, True):
            with self.subTest(deleting=deleting):
                tracking, orca = FakeTracking(pull()), FakeOrcaCli(checkout())

                def refuse(request, timeout):
                    if "/api/leases" in request.full_url and (request.data is not None) == deleting:
                        raise HTTPError(request.full_url, 409, "Conflict", Message(), io.BytesIO(b'{"error": "not yours"}'))
                    return tracking(request, timeout)

                code, _, err = self.finish(refuse, orca)
                self.assertEqual(code, 1)
                self.assertIn("not yours", err)
                self.assertEqual(tracking.writes, [])
                self.assertEqual(tracking.card["status"], "In Progress")
                self.assertNotIn("orchestration send", orca.verbs())

    def test_needs_the_session_identity(self):
        tracking, orca = FakeTracking(pull()), FakeOrcaCli(checkout())
        code, _, err = invoke("finish", tracking, orca, FLEET_DISPATCH_ID="")
        self.assertEqual((code, tracking.writes, orca.calls), (1, [], []))
        self.assertIn("FLEET_DISPATCH_ID", err)
