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
from fleet.store.accounts import AccountKey, AccountsStore, UsageReading, UsageWindow

REPO = "team/project"
SHA = "a" * 40
CODER = {"dispatch": "ctx_coder", "terminal": "pane-coder", "host": "mac", "account": "c1",
         "route": "codex/gpt-6.2-sol/medium", "tier": "normal"}
SESSION = {"FLEET_API_URL": "http://tracking.test"}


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
    """A tracking API with an in-memory issue, runs, accounts and lease rows."""

    def __init__(self):
        self.leases = [lease_row("coder", CODER)]
        self.comments = []
        self.body = "Kind: backend\nTier: normal"
        self.runs = {1: {"head_sha": SHA, "path": ".github/workflows/ci.yml", "run_number": 1,
                         "status": "completed", "conclusion": "success", "html_url": "https://github.test/r/1"}}
        self.accounts = [{"key": {"host": "mac", "agent": agent, "account": f"{agent[:2]}1"}, "available": True,
                          "reason": None, "windows": [], "observed_at": 1.0, "checked_at": 1.0, "stale": False,
                          "quota_until": None} for agent in ("codex", "claude")]
        self.writes = []
        self.project = {}

    def __call__(self, request, timeout):
        route = request.full_url.split("/api/")[1].split("?")[0]
        if request.data:
            body = json.loads(request.data)
            self.writes.append(body)
            try:
                reply = self.write(body)
            except PermissionError as error:
                raise HTTPError(request.full_url, 409, "Conflict", Message(),
                                io.BytesIO(json.dumps({"error": str(error)}).encode())) from None
        else:
            reply = self.read(route)
        return io.BytesIO(json.dumps(reply).encode())

    def read(self, route):
        rows = [row | {"age_seconds": time() - row["updated_at"]} for row in self.leases]
        return {
            "issues": lambda: {"stale": False, "data": {"number": 14, "body": self.body, "leases": rows,
                                                        "comments": self.comments}},
            "projects": lambda: [{"repository": REPO, "task_ci_workflow": "ci.yml"} | self.project],
            "runs": lambda: {"stale": False, "data": {str(key): run for key, run in self.runs.items()}},
            "accounts": lambda: {"usage": self.accounts},
            "leases": lambda: rows,
        }[route]()

    def write(self, body):
        role, action = body["role"], body["action"]
        row = next((row for row in self.leases if row["role"] == role), None)
        if action == "open":
            self.leases.append(lease_row(role, body["session"], commit=body["commit"]) | {"stage": body["stage"]})
            return None
        if row is None or (row["session"]["dispatch"], row["session"]["terminal"]) != (body["dispatch"], body["terminal"]):
            raise PermissionError("Current session does not own the lease")
        if action == "replace":
            row["session"] = dict(body["session"])
        elif action == "stage":
            row.update(stage=body["stage"], commit=body["commit"])
        elif action == "update":
            row["updated_at"] = time()
        elif action == "restart":
            row["restarts"] += row["restarts"] == body["previously"]
        elif action == "delete":
            self.leases.remove(row)
        return None

    def lease(self, role):
        return next((row for row in self.leases if row["role"] == role), None)


class FakeOrca:
    def __init__(self, fail_send=False):
        self.starts, self.sent, self.calls = [], [], []
        self.fail_send = fail_send

    def __call__(self, **_):
        return self

    def start_worker(self, *, before_start, **start):
        before_start()
        self.starts.append(start)
        number = len({entry["request"] for entry in self.starts})
        return {"dispatch": f"ctx_reviewer{number}", "terminal": f"pane-reviewer{number}"}

    def send_text(self, terminal, text):
        if self.fail_send:
            raise OrcaError("terminal gone")
        self.sent.append((terminal, text))

    def call(self, *args, **_):
        self.calls.append(args)
        return {}


class CommandCase(unittest.TestCase):
    def setUp(self):
        self.tracking, self.orca = FakeTracking(), FakeOrca()
        config = tempfile.TemporaryDirectory()
        self.addCleanup(config.cleanup)
        self.config = config.name
        AccountsStore(Path(self.config) / "accounts.sqlite3").record_check(
            "loop_run", {"checked_at": time(), "run": "run_fleet"})

    def read_usage(self, store, machine):
        """The just-in-time Orca read: what the rows of self.tracking.accounts say Orca shows now."""
        readings = {}
        for row in self.tracking.accounts:
            exhausted = () if row["available"] else (UsageWindow("session", 100, None),)
            readings[AccountKey(**row["key"])] = UsageReading(time(), (*(UsageWindow(**w) for w in row["windows"]), *exhausted))
        store.record_pass(readings, now=time())

    def invoke(self, *argv, dispatch="ctx_coder", terminal="pane-coder"):
        out, err = io.StringIO(), io.StringIO()
        env = SESSION | {"FLEET_DISPATCH_ID": dispatch, "ORCA_TERMINAL_HANDLE": terminal,
                         "FLEET_CONFIG_DIR": self.config}
        with (patch.dict(os.environ, env, clear=True), patch("fleet.cli.track.urlopen", self.tracking),
              patch("fleet.cli.review.check_accounts", self.read_usage),
              patch("fleet.cli.advise.check_accounts", self.read_usage),
              patch("fleet.cli.review.Orca", self.orca), patch("fleet.cli.advise.Orca", self.orca),
              patch("fleet.cli.verdict.Orca", self.orca),
              redirect_stdout(out), redirect_stderr(err)):
            code = main([*argv, "--repo", REPO, "--issue", "14", *(("--db", "project.sqlite3") if argv[0] in ("review", "advise") else ())])
        return code, out.getvalue() + err.getvalue()


class ReviewCommandTest(CommandCase):
    def test_starts_one_reviewer_on_the_next_model_of_the_tier(self):
        code, output = self.invoke("review", SHA)
        self.assertEqual(code, 0, output)
        [start] = self.orca.starts
        self.assertEqual((start["agent"], start["model"], start["effort"]), ("claude", "claude-sonnet-5-5", "medium"))
        self.assertEqual(start["title"], "#14 reviewer · claude-sonnet-5-5")
        self.assertEqual((start["run"], start["account"]), ("run_fleet", "cl1"))
        self.assertIn("fleet verdict PUSH|FIX", start["brief"])
        self.assertIn(f"FLEET_ISSUE=14 FLEET_ROLE=reviewer FLEET_DB={Path('project.sqlite3').absolute()}", start["brief"])
        self.assertIn("fleet lease update`", start["brief"])
        row = self.tracking.lease("reviewer")
        self.assertEqual((row["commit"], row["stage"]), (SHA, "Reviewing"))
        self.assertEqual(row["session"], {"dispatch": "ctx_reviewer1", "terminal": "pane-reviewer1", "host": "mac",
                                          "account": "cl1", "route": "claude/claude-sonnet-5-5/medium",
                                          "tier": "normal"})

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

    def test_a_second_start_is_refused_while_the_first_lease_is_live(self):
        self.assertEqual(self.invoke("review", SHA)[0], 0)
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

    def test_a_crash_before_the_replacement_is_live_replays_the_same_start(self):
        self.tracking.leases.append(lease_row("reviewer", CODER | {"dispatch": "ctx_old"}, commit=SHA, age=1000))
        real_write = self.tracking.write

        def crash_on_update(body):
            if body["action"] == "update":
                raise ConnectionError("crashed")
            return real_write(body)

        with patch.object(self.tracking, "write", crash_on_update):
            self.assertEqual(self.invoke("review", SHA)[0], 1)
        self.assertEqual(self.invoke("review", SHA)[0], 0)
        self.assertEqual(len({start["request"] for start in self.orca.starts}), 1)

    def test_no_reviewer_without_green_task_ci(self):
        for status, conclusion in (("in_progress", None), ("completed", "failure")):
            self.tracking.runs[1].update(status=status, conclusion=conclusion)
            code, output = self.invoke("review", SHA)
            self.assertEqual(code, 1)
            self.assertIn("ci.yml", output)
        self.tracking.runs.clear()
        self.assertEqual(self.invoke("review", SHA)[0], 1)
        self.assertEqual(self.orca.starts, [])

    def test_a_pr_workflow_run_clears_a_fix_branch(self):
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

    def test_a_ui_ticket_has_no_reviewer(self):
        self.tracking.body = "Kind: UI\nTier: normal"
        code, output = self.invoke("review", SHA)
        self.assertEqual((code, self.orca.starts), (0, []))
        self.assertIn("no reviewer", output)

    def test_a_legacy_ui_tier_line_has_no_reviewer(self):
        self.tracking.body = "Tier: UI, simple"
        code, output = self.invoke("review", SHA)
        self.assertEqual((code, self.orca.starts), (0, []))
        self.assertIn("no reviewer", output)

    def test_the_tier_moves_at_the_third_fix_and_not_before(self):
        self.tracking.comments += [verdict("FIX"), verdict("FIX"), verdict("FIX", tier="hard"),
                                   verdict("FIX", association="NONE")]
        self.assertEqual(self.invoke("review", SHA)[0], 0)
        self.assertEqual(len(self.orca.starts), 1)
        self.tracking.leases.remove(self.tracking.lease("reviewer"))
        self.tracking.comments.append(verdict("FIX"))
        code, output = self.invoke("review", SHA)
        self.assertEqual((code, len(self.orca.starts)), (3, 1))
        self.assertIn("moves to tier hard", output)
        self.assertEqual(self.orca.calls, [])

    def test_a_ruling_restarts_the_fix_count(self):
        self.tracking.comments += [verdict("FIX")] * 3 + [comment("Ruling: keep going")]
        self.assertEqual(self.invoke("review", SHA)[0], 0)

    def test_a_third_fix_at_the_top_tier_is_listed_for_a_decision(self):
        self.tracking.leases[0]["session"]["tier"] = "top"
        self.tracking.comments += [verdict("FIX", tier="top")] * 3
        code, output = self.invoke("review", SHA)
        self.assertEqual((code, self.orca.starts), (3, []))
        [ask] = self.orca.calls
        self.assertEqual(ask[:4], ("orchestration", "ask", "--from", "pane-coder"))
        self.assertIn("decision", output)

    def test_a_third_fix_on_hard_starts_nothing_and_asks_for_a_decision(self):
        self.tracking.leases[0]["session"]["tier"] = "hard"
        self.tracking.comments += [verdict("FIX", tier="hard")] * 3
        code, output = self.invoke("review", SHA)
        self.assertEqual((code, self.orca.starts), (3, []))
        self.assertEqual(self.orca.calls[0][:2], ("orchestration", "ask"))
        self.assertIsNone(self.tracking.lease("reviewer"))


class AdviseCommandTest(CommandCase):
    def setUp(self):
        super().setUp()
        self.tracking.leases[0]["session"]["tier"] = "hard"

    def test_starts_a_read_only_top_advisor_in_its_own_lease_and_keeps_the_coder(self):
        code, output = self.invoke("advise", SHA, "--reason", "same failure after 3 fixes")
        self.assertEqual(code, 0, output)
        [start] = self.orca.starts
        self.assertEqual((start["model"], start["title"]), ("claude-fable-5-2", "#14 advisor · claude-fable-5-2"))
        self.assertIn("same failure after 3 fixes", start["brief"])
        self.assertIn("Edit and commit nothing", start["brief"])
        self.assertIn("gh pr checks", start["brief"])
        self.assertIn("fleet verdict DIAGNOSIS", start["brief"])
        row = self.tracking.lease("advisor")
        self.assertEqual((row["stage"], row["session"]["tier"]), ("Advising 1", "top"))
        self.assertEqual(self.tracking.lease("coder")["session"]["tier"], "hard")
        self.assertIsNone(self.tracking.lease("reviewer"))

    def test_it_needs_no_green_ci_and_does_not_block_review(self):
        self.tracking.runs[1]["conclusion"] = "failure"
        self.assertEqual(self.invoke("advise", SHA, "--reason", "red CI")[0], 0)
        self.tracking.runs[1]["conclusion"] = "success"
        self.assertEqual(self.invoke("review", SHA)[0], 0)
        self.assertIsNotNone(self.tracking.lease("reviewer"))

    def test_a_live_advisor_refuses_a_second_and_a_dead_one_is_replaced(self):
        self.assertEqual(self.invoke("advise", SHA, "--reason", "x")[0], 0)
        self.assertEqual(self.invoke("advise", SHA, "--reason", "x")[0], 1)
        self.tracking.lease("advisor").update(updated_at=0)
        self.assertEqual(self.invoke("advise", SHA, "--reason", "x")[0], 0)
        self.assertEqual(len({s["request"] for s in self.orca.starts}), 2)

    def test_a_later_escalation_after_a_diagnosis_is_a_new_round(self):
        self.tracking.comments.append(comment(f"Diagnosis: advice 1 at {SHA}\nTier: top\n\ncause"))
        self.assertEqual(self.invoke("advise", SHA, "--reason", "again")[0], 0)
        self.assertEqual(self.tracking.lease("advisor")["stage"], "Advising 2")
        self.assertIn(":advisor:2:", self.orca.starts[0]["request"])

    def test_only_the_coder_session_may_advise(self):
        self.assertEqual(self.invoke("advise", SHA, "--reason", "x", dispatch="ctx_other")[0], 1)
        self.assertEqual(self.orca.starts, [])


if __name__ == "__main__":
    unittest.main()
