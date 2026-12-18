import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from contextlib import redirect_stderr, redirect_stdout
from email.message import Message
from time import time
from unittest.mock import patch
from urllib.error import HTTPError
from fleet.cli import main
from fleet.orca import OrcaError
from fleet.orca.adapter import retry_id
from fleet.store.accounts import AccountKey, AccountsStore, UsageReading, UsageWindow
from fleet.tracking.api import Project, Tracking

REPO = "team/project"
SHA = "a" * 40
CODER = {"dispatch": "ctx_coder", "terminal": "pane-coder", "host": "mac", "account": "c1",
         "route": "codex/gpt-6.2-sol/medium", "tier": "normal"}
SESSION = {"FLEET_API_URL": "http://tracking.test"}
BASE = "0" * 40


def lease_row(role, session, *, commit=None, age=0, restarts=0):
    now = time()
    return {"issue": 14, "role": role, "repository": REPO, "stage": "Reviewing", "commit": commit,
            "session": dict(session), "restarts": restarts, "started_at": now - age, "updated_at": now - age,
            "prompted_at": None}


def comment(body, association="OWNER"):
    return {"body": body, "author_association": association, "html_url": "https://github.test/c/0"}


def verdict(kind, sha="b" * 40, tier="normal", association="OWNER"):
    return comment(f"REVIEW VERDICT: {kind} {sha}\nTier: {tier}\n\nfindings", association)


class FakeTracking:
    def __init__(self):
        self.leases = [lease_row("coder", CODER) | {"coder_routes": [CODER["route"], CODER["route"]]}]
        self.coder_sessions = [{"dispatch": CODER["dispatch"], "route": CODER["route"], "started_at": 1.0, "base": BASE}]
        self.authors, self.ancestry, self.legacy = {}, {}, False
        self.comments, self.cached_comments, self.body = [], [], "Kind: backend\nTier: normal"
        self.heads = {"task/14": SHA}
        self.runs = {1: {"head_sha": SHA, "path": ".github/workflows/ci.yml", "run_number": 1,
                         "status": "completed", "conclusion": "success", "html_url": "https://github.test/r/1"}}
        self.accounts = [{"key": {"host": "mac", "agent": agent, "account": f"{agent[:2]}1"}, "available": True,
                          "reason": None, "windows": [], "observed_at": 1.0, "checked_at": 1.0, "stale": False,
                          "quota_until": None} for agent in ("codex", "claude")]
        self.writes, self.project = [], {}

    def __call__(self, request, timeout):
        route = request.full_url.split("/api/")[1].split("?")[0]
        if request.data:
            body = json.loads(request.data)
            self.writes.append(body)
            try:
                reply = None if route == "cards" else self.write(body)
            except PermissionError as error:
                raise HTTPError(request.full_url, 409, "Conflict", Message(),
                                io.BytesIO(json.dumps({"error": str(error)}).encode())) from None
        else:
            reply = self.read(route)
            if route == "issues":
                if "fresh=1" in request.full_url:
                    self.cached_comments = self.comments.copy()
                reply["data"]["comments"] = self.cached_comments
        return io.BytesIO(json.dumps(reply).encode())

    def read(self, route):
        rows = [row | {"age_seconds": time() - row["updated_at"]} for row in self.leases]
        sessions = {} if self.legacy else {"coder_sessions": self.coder_sessions}
        return {
            "issues": lambda: {"stale": False, "data": {"number": 14, "body": self.body, "leases": rows,
                                                        "comments": self.comments} | sessions},
            "projects": lambda: [{"repository": REPO, "task_ci_workflow": "ci.yml"} | self.project],
            "runs": lambda: {"stale": False, "data": {str(key): run for key, run in self.runs.items()}},
            "heads": lambda: {"stale": False, "data": self.heads},
            "accounts": lambda: {"usage": self.accounts},
            "leases": lambda: rows,
        }[route]()

    def write(self, body):
        role, action = body["role"], body["action"]
        row = next((row for row in self.leases if row["role"] == role), None)
        self.authors[role] = body.get("author_route", self.authors.get(role))
        if action == "open":
            self.leases.append(lease_row(role, body["session"], commit=body["commit"]) |
                               {"stage": body["stage"], "same_model_fallback": body.get("same_model_fallback", False)})
            return None
        if row is None or (row["session"]["dispatch"], row["session"]["terminal"]) != (body["dispatch"], body["terminal"]):
            raise PermissionError("Current session does not own the lease")
        if action == "replace":
            row.update(session=dict(body["session"]), same_model_fallback=body.get("same_model_fallback", False),
                       **{key: body[key] for key in ("stage", "commit") if key in body})
            if "stage" in body:
                row["updated_at"] = time()
            if "previously" in body:
                row["restarts"] += row["restarts"] == body["previously"]
            spawned = self.lease("coder").setdefault("spawned", [])
            if body.get("spawned_by") and body["session"]["dispatch"] not in spawned:
                spawned.append(body["session"]["dispatch"])
        elif action == "stage":
            row.update(stage=body["stage"], commit=body["commit"])
        elif action == "update":
            row["updated_at"] = time()
        elif action == "restart":
            row["restarts"] += row["restarts"] == body["previously"]
        elif action in {"escalate", "promote"}:
            if row.get("escalations", 0) < body["number"]:
                row.update(escalations=body["number"], escalation_reason=body["reason"])
            if action == "promote":
                row.update(session=body["session"], tier_started_at=time())
        elif action in {"delete", "verdict"}:
            self.leases.remove(row)
        return None

    def lease(self, role):
        return next((row for row in self.leases if row["role"] == role), None)


class FakeOrca:
    def __init__(self, fail_send=False):
        self.starts, self.sent, self.calls, self.stopped, self.closed = [], [], [], [], []
        self.close_terminal = self.closed.append
        self.mail, self.fail_send = {}, fail_send

    def __call__(self, **_):
        return self

    def start_worker(self, *, before_start, **start):
        before_start()
        self.starts.append(start)
        number = len({entry["request"] for entry in self.starts})
        return {"dispatch": f"ctx_reviewer{number}", "terminal": f"pane-reviewer{number}", "account": start["account"]}

    def show_terminal(self, terminal, *, timeout):
        return {"terminal": {"connected": terminal not in self.closed}}

    def stop_worker(self, dispatch, *, terminal=None):
        self.stopped.append(dispatch)

    def worker_state(self, dispatch, timeout=20, *, terminal=None):
        if dispatch in self.stopped:
            raise OrcaError("worker-show failed", "dispatch_not_found")
        return {"worker": {"agentTerminalHandle": terminal}}
    stop_target = worker_state
    def send_text(self, terminal, text):
        if self.fail_send:
            raise OrcaError("terminal gone")
        self.sent.append((terminal, text))

    def send_mail(self, *, request, **message):
        if self.fail_send:
            raise OrcaError("terminal gone")
        self.mail.setdefault(request, message)
        return request

    def call(self, *args, **_):
        self.calls.append(args)
        return {}


class CommandCase(unittest.TestCase):
    def setUp(self):
        self.tracking, self.orca = FakeTracking(), FakeOrca()
        self.config = self.enterContext(tempfile.TemporaryDirectory())
        Path(self.config, "config.toml").write_text('orca_route = ["codex", "claude", "antigravity", "grok"]\n', encoding="utf-8")
        Tracking({REPO: Project(Path(self.config) / "project.sqlite3")}, None,
                 accounts_database=Path(self.config) / "accounts.sqlite3").register_projects()
        AccountsStore(Path(self.config) / "accounts.sqlite3").record_check(
            "loop_run", {"checked_at": time(), "run": "run_fleet"})

    def read_usage(self, store, machine):
        readings = {}
        for row in self.tracking.accounts:
            exhausted = () if row["available"] else (UsageWindow("session", 100, None),)
            readings[AccountKey(**row["key"])] = UsageReading(time(), (*(UsageWindow(**w) for w in row["windows"]), *exhausted))
        store.record_pass(readings, now=time())

    def invoke(self, *argv, dispatch="ctx_coder", terminal="pane-coder", role=None):
        out, err = io.StringIO(), io.StringIO()
        env = SESSION | {"FLEET_DISPATCH_ID": dispatch, "ORCA_TERMINAL_HANDLE": terminal,
                         "FLEET_CONFIG_DIR": self.config}
        env.update({"FLEET_ROLE": role} if role else {})
        with (patch.dict(os.environ, env, clear=True), patch("fleet.cli.track.urlopen", self.tracking),
              patch("fleet.orca.custody.Path.home", return_value=Path(self.config)),
              patch("fleet.cli.review.check_accounts", self.read_usage),
              patch("fleet.cli.advise.check_accounts", self.read_usage), patch("fleet.cli.promote.check_accounts", self.read_usage),
              patch("fleet.cli.review.Orca", self.orca), patch("fleet.cli.advise.Orca", self.orca),
              patch("fleet.cli.review.contains", create=True,
                    new=lambda base, commit: self.tracking.ancestry.get(base, {}).get(commit, False)),
              patch("fleet.cli.verdict.Orca", self.orca), patch("fleet.cli.promote.Orca", self.orca),
              redirect_stdout(out), redirect_stderr(err)):
            db = str(Path(self.config) / "project.sqlite3")
            issue = () if argv[0] == "escalate" else ("--issue", "14")
            code = main([*argv, "--repo", REPO, *issue, *(("--db", db) if argv[0] in ("review", "advise", "escalate") else ())])
        return code, out.getvalue() + err.getvalue()


class ReviewCommandTest(CommandCase):
    def test_a_retried_launch_keeps_the_first_accounts_lease_when_availability_changes(self):
        original = self.tracking.accounts[1]
        original["windows"] = [{"name": "session", "used_percent": 10, "resets_at": None}]
        alternate = original | {"key": original["key"] | {"account": "cl2"},
                                "windows": [{"name": "session", "used_percent": 50, "resets_at": None}]}
        self.tracking.accounts.append(alternate)
        with patch.object(self.tracking, "write", side_effect=ConnectionError("receipt lost")):
            self.assertEqual(self.invoke("review", SHA)[0], 1)
        original["available"] = False
        code, output = self.invoke("review", SHA)
        self.assertEqual(code, 0, output)
        self.assertEqual([start["account"] for start in self.orca.starts], ["cl1", "cl1"])
        self.assertEqual(self.tracking.lease("reviewer")["session"]["account"], "cl1")

    def test_a_failed_legacy_start_can_retry_on_another_route_for_the_same_head(self):
        starts = {}
        real_start = self.orca.start_worker

        def start_on_route(*, before_start, **start):
            request = start["request"]
            route = (start["agent"], start["model"], start["effort"])
            first_route = starts.setdefault(request, route)
            if first_route != route:
                raise OrcaError("request_mismatch", code="request_mismatch")
            if route[0] == "claude":
                raise OrcaError("reviewer start failed")
            return real_start(before_start=before_start, **start)

        def request_show(*args, **_):
            self.assertEqual(args[:3], ("orchestration", "request-show", "--request"))
            return {"state": "completed", "method": "orchestration.workerStart", "receipt": {"state": "failed"}}

        with (patch.object(self.orca, "start_worker", start_on_route),
              patch.object(self.orca, "call", request_show)):
            self.assertEqual(self.invoke("review", SHA)[0], 1)
            self.assertIsNone(self.tracking.lease("reviewer"))
            self.tracking.accounts[1]["available"] = False
            self.tracking.accounts.append(
                self.tracking.accounts[0] | {"key": {"host": "mac", "agent": "antigravity", "account": "ag1"}}
            )
            code, output = self.invoke("review", SHA)
        self.assertEqual(code, 0, output)
        self.assertEqual(len(starts), 2)
        self.assertEqual(self.tracking.lease("reviewer")["session"]["route"], "antigravity/gemini-4-neon-high/-")
        self.assertEqual([row["role"] for row in self.tracking.leases].count("reviewer"), 1)

    def test_a_changed_route_replays_a_reserved_start_until_its_retry_is_stopped(self):
        sonnet = "claude/claude-sonnet-5-5/medium"
        self.tracking.lease("coder")["session"]["route"] = sonnet
        self.tracking.lease("coder")["coder_routes"] = [sonnet, CODER["route"], sonnet]
        self.tracking.coder_sessions.append({"dispatch": "ctx_2", "route": sonnet, "started_at": 2.0, "base": "5" * 40})
        with patch.object(self.tracking, "write", side_effect=ConnectionError("receipt lost")):
            self.assertEqual(self.invoke("review", SHA)[0], 1)
        [original] = self.orca.starts
        self.tracking.accounts[0]["available"] = False
        self.tracking.accounts.append(self.tracking.accounts[1] | {"key": {"host": "mac", "agent": "antigravity",
                                                                           "account": "ag1"}})
        retry_stopped = False

        def inspect(_, command, flag, value, *_rest):
            if command == "worker-show":
                stopped = value == "ctx_original" or retry_stopped
                return {"worker": {"state": "stopped" if stopped else "running"},
                        "terminalResource": {"releaseState": "released" if stopped else "retained"}}
            receipt = {"state": "outcome_unknown", "turnStart": "unobserved", "dispatchId": "ctx_original"}
            if value != retry_id(original["request"]):
                receipt = {"state": "running", "dispatchId": "ctx_retry"}
            return {"state": "completed", "method": "orchestration.workerStart", "receipt": receipt}

        with patch.object(self.orca, "call", inspect):
            with patch.object(self.tracking, "write", side_effect=ConnectionError("receipt lost")):
                code, output = self.invoke("review", SHA)
                self.assertEqual(code, 1, output)
                self.assertIn("receipt lost", output)
            self.assertEqual(self.orca.starts[1]["request"], original["request"])
            retry_stopped = True
            code, output = self.invoke("review", SHA)
        self.assertEqual(code, 0, output)
        self.assertNotEqual(self.orca.starts[2]["request"], original["request"])
        self.assertEqual(self.tracking.lease("reviewer")["session"]["route"], "antigravity/gemini-4-neon-high/-")

    def test_a_second_start_is_refused_while_the_first_lease_is_live(self):
        self.assertEqual(self.invoke("review", SHA)[0], 0)
        code, output = self.invoke("review", SHA)
        self.assertEqual(code, 1)
        self.assertIn("live reviewer", output)
        self.assertEqual(len(self.orca.starts), 1)

    def test_a_recently_idle_reviewer_is_not_replaced(self):
        self.assertEqual(self.invoke("review", SHA)[0], 0)
        row = self.tracking.lease("reviewer")
        row["harness"] = {"turn": {"phase": "idle", "at": time(), "tools": {}}}
        code, output = self.invoke("review", SHA)
        self.assertEqual(code, 1)
        self.assertIn("live reviewer", output)
        self.assertEqual(len(self.orca.starts), 1)

    def test_a_dead_reviewer_is_replaced_in_the_same_row(self):
        self.assertEqual(self.invoke("review", SHA)[0], 0)
        self.tracking.lease("reviewer")["updated_at"] -= 16 * 60
        code, output = self.invoke("review", SHA)
        self.assertEqual(code, 0, output)
        first, second = self.orca.starts
        self.assertNotEqual(first["request"], second["request"])
        row = self.tracking.lease("reviewer")
        self.assertEqual((row["session"]["dispatch"], row["restarts"]), ("ctx_reviewer2", 1))
        self.assertLess(time() - row["updated_at"], 60)
        self.assertEqual([r["role"] for r in self.tracking.leases].count("reviewer"), 1)

    def test_no_reviewer_without_green_task_ci(self):
        for status, conclusion in (("in_progress", None), ("completed", "failure")):
            self.tracking.runs[1].update(status=status, conclusion=conclusion)
            code, output = self.invoke("review", SHA)
            self.assertEqual(code, 1)
            self.assertIn("ci.yml", output)
        self.tracking.runs.clear()
        for branch in ("task/14", "feasibility/14"):
            with self.subTest(branch=branch):
                self.tracking.heads = {branch: SHA}
                code, output = self.invoke("review", SHA)
                self.assertEqual(code, 1)
                self.assertIn("no ci.yml run for aaaaaaa yet", output)
        self.assertEqual(self.orca.starts, [])

    def test_review_refuses_a_fix_branch_with_no_pr_workflow(self):
        self.tracking.body += "\nBranch: `fix/14`"
        self.tracking.heads = {"fix/14": SHA}
        self.tracking.runs.clear()
        code, output = self.invoke("review", SHA)
        self.assertEqual(code, 1)
        self.assertIn("branch prefix 'fix/' is outside task CI coverage (task/**, feasibility/**)", output)
        self.assertEqual(self.orca.starts, [])

    def test_a_pr_workflow_run_clears_a_fix_branch(self):
        self.tracking.heads = {"fix/14": SHA}
        self.tracking.runs[1].update(path=".github/workflows/pr.yml", head_branch="fix/14")
        self.assertEqual(self.invoke("review", SHA)[0], 1)
        self.tracking.project = {"pr_ci_workflow": "pr.yml"}
        code, output = self.invoke("review", SHA)
        self.assertEqual(code, 0)
        self.assertIn("pr.yml", output)

    def test_a_pr_workflow_run_does_not_clear_a_task_branch(self):
        self.tracking.project = {"pr_ci_workflow": "pr.yml"}
        self.tracking.runs[1].update(status="in_progress", conclusion=None)
        self.tracking.runs[2] = {"head_sha": SHA, "path": ".github/workflows/pr.yml", "run_number": 1,
                                 "head_branch": "task/14", "status": "completed", "conclusion": "success"}
        self.assertEqual(self.invoke("review", SHA)[0], 1)
        self.assertEqual(self.orca.starts, [])

    def test_only_the_coder_session_starts_its_reviewer(self):
        code, output = self.invoke("review", SHA, dispatch="ctx_other")
        self.assertEqual(code, 1)
        self.assertIn("coder lease", output)
        self.assertEqual(self.orca.starts, [])

    def test_a_reviewed_commit_starts_no_second_reviewer(self):
        self.tracking.comments.append(verdict("PUSH", SHA))
        code, output = self.invoke("review", SHA)
        self.assertEqual((code, self.orca.starts), (0, []))
        self.assertIn("already has a verdict", output)

    def test_a_ui_ticket_starts_a_ui_reviewer(self):
        self.tracking.body = "Kind: UI\nTier: normal"
        code, output = self.invoke("review", SHA)
        self.assertEqual(code, 0, output)
        [start] = self.orca.starts
        self.assertEqual(start["agent"], "claude")
        self.assertIn("ui-review skill", start["brief"])
        self.assertIn("as rendered", start["brief"])

    def test_a_ui_ticket_has_no_reviewer_when_the_project_turns_ui_review_off(self):
        self.tracking.project["ui_review"] = False
        for body in ("Kind: UI\nTier: normal", "Tier: UI, simple"):
            with self.subTest(body=body):
                self.tracking.body = body
                code, output = self.invoke("review", SHA)
                self.assertEqual((code, self.orca.starts), (0, []))
                self.assertIn("no reviewer", output)

    def test_a_backend_reviewer_brief_does_not_load_ui_review(self):
        code, output = self.invoke("review", SHA)
        self.assertEqual(code, 0, output)
        self.assertNotIn("ui-review", self.orca.starts[0]["brief"])

    def test_three_fixes_without_advice_do_not_interrupt_review(self):
        self.tracking.comments += [verdict("FIX", char * 40) for char in "bcd"]
        code, output = self.invoke("review", SHA)
        self.assertEqual((code, len(self.orca.starts)), (0, 1), output)
        self.assertEqual(self.tracking.lease("coder")["session"]["tier"], "normal")
        self.assertEqual(self.orca.calls, [])

    def test_a_ruling_restarts_the_fix_count(self):
        self.tracking.comments += [verdict("FIX")] * 3 + [comment("Ruling: keep going")]
        self.assertEqual(self.invoke("review", SHA)[0], 0)

    def test_three_hard_fixes_do_not_ask_or_interrupt_review(self):
        self.tracking.leases[0]["session"]["tier"] = "hard"
        self.tracking.comments += [verdict("FIX", char * 40, tier="hard") for char in "bcd"]
        code, output = self.invoke("review", SHA)
        self.assertEqual((code, len(self.orca.starts)), (0, 1), output)
        self.assertEqual(self.orca.calls, [])
        self.assertEqual(self.tracking.lease("coder")["session"]["tier"], "hard")


if __name__ == "__main__":
    unittest.main()
