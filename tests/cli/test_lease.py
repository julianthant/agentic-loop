import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

from fleet.cli import main
from fleet.loop.decide.liveness import liveness_action
from fleet.store import LeaseSession, SessionMismatch, open_project
from fleet.tracking.api.leases import apply_lease, lease_arguments
from fleet.tracking.api.state import Project, Tracking


class LeaseCommandTest(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(directory) / "project.sqlite3"
        self.store = self.enterContext(open_project(self.path, clock=lambda: 1000))
        self.env = {
            "FLEET_DB": str(self.path),
            "FLEET_DISPATCH_ID": "current",
            "ORCA_TERMINAL_HANDLE": "pane-one",
        }

    def add_leases(self):
        for role, dispatch in (("coder", "current"), ("reviewer", "different")):
            session = LeaseSession(dispatch, "pane-one", "host-one", "seat-one", "route-one", "normal")
            self.store.open_lease(42, role, repository="example/project", stage="working", session=session)
            self.store.mark_prompted(42, role)

    def invoke(self, args, **env):
        output = io.StringIO()
        with patch.dict(os.environ, self.env | env, clear=True), redirect_stderr(output):
            result = main(["lease", "update", *args])
        return result, output.getvalue()

    def test_updates_explicit_issue_and_role(self):
        self.add_leases()
        result, error = self.invoke(
            ["--db", str(self.path), "--issue", "42", "--role", "coder"],
            FLEET_DB="unused.sqlite3", FLEET_ISSUE="41", FLEET_ROLE="reviewer",
        )

        self.assertEqual((result, error), (0, ""))
        coder, reviewer = self.store.list_leases()
        self.assertGreater(coder.updated_at, 1000)
        self.assertIsNone(coder.prompted_at)
        self.assertEqual((reviewer.updated_at, reviewer.prompted_at), (1000, 1000))

    def test_updates_issue_and_role_from_environment(self):
        self.add_leases()

        self.assertEqual(self.invoke([], FLEET_ISSUE="42", FLEET_ROLE="coder"), (0, ""))
        self.assertGreater(self.store.list_leases()[0].updated_at, 1000)

    def test_tool_hook_event_records_its_deadline_on_the_owned_lease(self):
        self.add_leases()
        event = {"kind": "tool-start", "id": "long-tool", "timeout": 3600}
        self.assertEqual(self.invoke(["--event", json.dumps(event)], FLEET_ISSUE="42", FLEET_ROLE="coder"), (0, ""))
        coder, reviewer = self.store.list_leases()
        self.assertEqual(coder.harness["turn"]["tools"], {"long-tool": coder.updated_at + 3600})
        self.assertIsNone(reviewer.harness)

    def test_hook_is_quiet_outside_a_fleet_session_and_uses_its_real_owner_inside(self):
        self.add_leases()
        env = self.env | {"FLEET_REPO": "example/project", "FLEET_ISSUE": "42", "FLEET_ROLE": "coder"}
        payload = {"hook_event_name": "PreToolUse", "tool_use_id": "codex-call",
                   "tool_input": {"command": "fleet bounded 3600 -- ./verify"}}
        with patch.dict(os.environ, {}, clear=True), patch("sys.stdin", io.StringIO("not JSON")):
            self.assertEqual(main(["lease", "hook"]), 0)
        with patch.dict(os.environ, env, clear=True), patch("sys.stdin", io.StringIO(json.dumps(payload))):
            self.assertEqual(main(["lease", "hook"]), 0)
        coder, reviewer = self.store.list_leases()
        self.assertEqual(coder.harness["turn"]["tools"], {"codex-call": coder.updated_at + 3600})
        self.assertIsNone(reviewer.harness)

    def test_rejected_before_execution_without_a_post_hook(self):
        self.add_leases()
        env = self.env | {"FLEET_REPO": "example/project", "FLEET_ISSUE": "42", "FLEET_ROLE": "coder"}
        transcript = self.path.with_name("lead.jsonl")
        transcript.touch()

        def hook(name, call):
            payload = {"hook_event_name": name, "session_id": "lead", "transcript_path": str(transcript),
                       "tool_name": "Bash", "tool_use_id": call}
            with patch.dict(os.environ, env, clear=True), patch("sys.stdin", io.StringIO(json.dumps(payload))):
                self.assertEqual(main(["lease", "hook"]), 0)
            return self.store.list_leases()[0]

        deadline = hook("PreToolUse", "rejected").harness["turn"]["tools"]["rejected"]
        transcript.write_text(json.dumps({
            "type": "user", "sessionId": "lead", "isSidechain": False,
            "message": {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "rejected", "is_error": True, "content": "hook denied"},
            ]},
        }) + "\n")
        next_call = hook("PreToolUse", "later")
        self.assertEqual(next_call.harness["turn"]["tools"], {"later": next_call.updated_at + 120})
        for name in ("PostToolUse", "PostToolUseFailure"):
            lease = hook(name, "later")
            self.assertEqual(lease.harness["turn"]["tools"], {})
            self.assertIsNone(liveness_action(lease, deadline + 240, 600, 900))

    def test_remote_hook_reconciles_only_lead_results_on_the_owned_roadmap_row(self):
        self.add_leases()
        repo = "example/project"
        tracking = Tracking({repo: Project(self.path)}, None)
        env = self.env | {"FLEET_REPO": repo, "FLEET_ISSUE": "42", "FLEET_ROLE": "coder", "FLEET_DB": "",
                          "FLEET_API_URL": "https://tracking.example", "FLEET_API_TOKEN": "test-token"}
        transcript = self.path.with_name("lead.jsonl")

        def hook(call, **extra):
            payload = {"hook_event_name": "PreToolUse", "session_id": "lead", "tool_use_id": call,
                       "transcript_path": str(transcript)} | extra
            with patch.dict(os.environ, env, clear=True), patch("sys.stdin", io.StringIO(json.dumps(payload))), \
                    patch("fleet.cli.track.urlopen") as send:
                send.return_value.__enter__.return_value = io.StringIO("{}")
                self.assertEqual(main(["lease", "hook"]), 0)
                if not send.called:
                    return
                data = send.call_args.args[0].data
                self.assertNotIn(b"private", data)
                self.assertNotIn(bytes(str(transcript), "utf-8"), data)
                body = json.loads(data)
                action, role = lease_arguments(body)
                with self.assertRaises(SessionMismatch):
                    apply_lease(self.store, repo, 42, role, action, body | {"dispatch": "stale"})
                apply_lease(self.store, repo, 42, role, action, body)

        def tools():
            return tracking.leases(repo)[0]["harness"]["turn"]["tools"]

        hook("success")
        hook("failure")
        hook("parallel")
        deadlines = tools()
        transcript.write_text(json.dumps({
            "type": "user", "sessionId": "lead", "isSidechain": False,
            "message": {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": call, "is_error": error, "content": "private"}
                for call, error in [("success", False), ("failure", True), ("private-id", False)]
            ]},
        }) + "\n")
        hook("parallel", agent_id="nested", hook_event_name="PostToolUse")
        hook("parallel", session_id="other", hook_event_name="PostToolUse")
        self.assertEqual(tools(), deadlines)
        hook("parallel")
        self.assertEqual(tools(), {"parallel": deadlines["parallel"]})
        hook("success", hook_event_name="PostToolUse")
        hook("failure")
        self.assertEqual(tools(), {"parallel": deadlines["parallel"]})

    def test_native_claude_timeout_and_tool_failure_events(self):
        self.add_leases()
        env = self.env | {"FLEET_REPO": "example/project", "FLEET_ISSUE": "42", "FLEET_ROLE": "coder"}
        payload = {"hook_event_name": "PreToolUse", "tool_use_id": "claude-call", "tool_input": {"timeout": 3600000}}
        with patch.dict(os.environ, env, clear=True), patch("sys.stdin", io.StringIO(json.dumps(payload))):
            self.assertEqual(main(["lease", "hook"]), 0)
        [coder, _] = self.store.list_leases()
        self.assertEqual(coder.harness["turn"]["tools"], {"claude-call": coder.updated_at + 3600})
        payload["hook_event_name"] = "PostToolUseFailure"
        with patch.dict(os.environ, env, clear=True), patch("sys.stdin", io.StringIO(json.dumps(payload))):
            self.assertEqual(main(["lease", "hook"]), 0)
        self.assertEqual(self.store.list_leases()[0].harness["turn"]["tools"], {})

    def test_hook_reads_the_latest_model_from_the_session_transcript(self):
        self.add_leases()
        env = self.env | {"FLEET_REPO": "example/project", "FLEET_ISSUE": "42", "FLEET_ROLE": "coder"}
        transcript = self.path.with_name("session.jsonl")
        contexts = [
            {"type": "turn_context", "payload": {"model": "gpt-sol"}},
            {"type": "event_msg", "payload": {"type": "thread_settings_applied",
                                             "thread_settings": {"model": "gpt-luna"}}},
        ]
        claude = [
            {"type": "assistant", "message": {"model": "claude-opus"}},
            {"type": "assistant", "message": {"model": "<synthetic>"}},
            {"type": "assistant", "isSidechain": True, "message": {"model": "claude-haiku"}},
        ]
        for records, model in [(contexts, "gpt-luna"), (contexts[::-1], "gpt-sol"), (claude, "claude-opus")]:
            with self.subTest(model=model):
                tail = json.dumps({"type": "tool_result", "output": "x" * 70_000})
                transcript.write_text("\n".join([*(json.dumps(row) for row in records), tail, "{partial"]))
                payload = {"hook_event_name": "PreToolUse", "tool_use_id": model, "transcript_path": str(transcript),
                           "session_id": "lead-session"}
                with patch.dict(os.environ, env, clear=True), patch("sys.stdin", io.StringIO(json.dumps(payload))):
                    self.assertEqual(main(["lease", "hook"]), 0)
                self.assertEqual(self.store.list_leases()[0].harness["model"], model)

    def test_subagent_and_nested_session_hooks_do_not_replace_the_lead_model(self):
        self.add_leases()
        env = self.env | {"FLEET_REPO": "example/project", "FLEET_ISSUE": "42", "FLEET_ROLE": "coder"}
        base = {"hook_event_name": "UserPromptSubmit", "session_id": "lead-session",
                "transcript_path": str(self.path.with_name("lead.jsonl"))}
        Path(base["transcript_path"]).write_text(json.dumps({
            "type": "turn_context", "payload": {"model": "gpt-sol"},
        }))

        def hook(payload):
            with patch.dict(os.environ, env, clear=True), patch("sys.stdin", io.StringIO(json.dumps(payload))):
                self.assertEqual(main(["lease", "hook"]), 0)

        hook(base)
        hook(base | {"agent_id": "agent-1", "model": "gpt-luna",
                     "transcript_path": str(self.path.with_name("subagent.jsonl"))})
        hook(base | {"session_id": "nested-session", "model": "gpt-luna",
                     "transcript_path": str(self.path.with_name("nested.jsonl"))})
        lease = self.store.list_leases()[0]
        self.assertEqual((lease.harness["model"], lease.harness["model_session_id"]), ("gpt-sol", "lead-session"))

    def test_background_tools_keep_worker_live_without_finishing_lead_calls(self):
        self.add_leases()
        env = self.env | {"FLEET_REPO": "example/project", "FLEET_ISSUE": "42", "FLEET_ROLE": "coder"}
        now = 1000

        def hook(name, call=None, **extra):
            payload = {"hook_event_name": name, "tool_use_id": call, "session_id": "lead", "model": "lead-model"} | extra
            with patch.dict(os.environ, env, clear=True), patch("sys.stdin", io.StringIO(json.dumps(payload))), \
                    patch("fleet.cli.lease.open_project", lambda path: open_project(path, clock=lambda: now)):
                self.assertEqual(main(["lease", "hook"]), 0)
            return self.store.list_leases()[0]

        for nested in ({"agent_id": "child"}, {"session_id": "other"}):
            with self.subTest(nested=nested):
                hook("UserPromptSubmit")
                hook("PreToolUse", f"agent-{now}")
                hook("PostToolUse", f"agent-{now}")
                hook("Stop")
                self.store.mark_prompted(42, "coder")
                for minute in range(24):
                    now += 60
                    for name in ("PreToolUse", "PostToolUse"):
                        lease = hook(name, f"bash-{minute}", model="child-model", **nested)
                        self.assertEqual(lease.harness["turn"]["tools"], {})
                        self.assertEqual((lease.updated_at, lease.prompted_at), (now, None))
                        self.assertEqual((lease.harness["turn"]["phase"], lease.harness["turn"]["at"]),
                                         ("generating", now))
                        self.assertIsNone(liveness_action(lease, now, 600, 900))
                call = f"lead-{now}"
                hook("PreToolUse", call)
                now += 121
                hook("PostToolUseFailure", call, model="child-model", **nested)
                lease = hook("Stop", **nested)
                self.assertEqual((lease.harness["model_session_id"], lease.harness["model"]), ("lead", "lead-model"))
                self.assertEqual(lease.harness["turn"]["tools"], {call: now - 1})
                self.assertEqual(liveness_action(lease, now, 600, 900), "interrupt")
                hook("PostToolUse", call)

    def test_remote_heartbeat_posts_the_owner_without_opening_local_sqlite(self):
        self.add_leases()
        with patch("fleet.cli.track.urlopen") as open_url:
            open_url.return_value.__enter__.return_value = io.StringIO("{}")
            result = self.invoke(
                [], FLEET_DB="", FLEET_REPO="example/project", FLEET_ISSUE="42", FLEET_ROLE="coder",
                FLEET_API_URL="https://tracking.example", FLEET_API_TOKEN="test-token",
            )
        self.assertEqual(result, (0, ""))
        request = open_url.call_args.args[0]
        self.assertEqual(request.full_url, "https://tracking.example/api/leases?repo=example%2Fproject&number=42")
        self.assertEqual(request.get_header("Authorization"), "Bearer test-token")
        self.assertEqual(json.loads(request.data), {
            "action": "update", "role": "coder", "dispatch": "current", "terminal": "pane-one",
        })
        self.assertEqual(self.store.list_leases()[0].updated_at, 1000)

    def test_missing_lease_returns_nonzero_with_plain_error(self):
        result, error = self.invoke(["--issue", "42", "--role", "reviewer"])

        self.assertNotEqual(result, 0)
        self.assertEqual(error, "No lease for issue 42 (reviewer).\n")

    def test_other_role_cannot_be_refreshed_by_selecting_its_row(self):
        self.add_leases()
        result, error = self.invoke(["--issue", "42", "--role", "reviewer"])

        self.assertNotEqual(result, 0)
        self.assertEqual(error, "Current session does not own the lease for issue 42 (reviewer).\n")
        self.assertEqual(self.store.list_leases()[1].updated_at, 1000)


class BoundedCommandTest(unittest.TestCase):
    def test_bounded_command_preserves_exit_status_and_times_out(self):
        self.assertEqual(main(["bounded", "5", "--", sys.executable, "-c", "raise SystemExit(17)"]), 17)
        self.assertEqual(main(["bounded", "1", "--", sys.executable, "-c", "import time; time.sleep(20)"]), 124)
