import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from email.message import Message
from unittest.mock import patch
from urllib.error import HTTPError

from fleet.cli import main
from fleet.cli.ask import WAIT
from fleet.orca import Orca
from fleet.store import LeaseSession, open_project
from tests.orca.test_adapter import Runner, ok


class AskCommandTest(unittest.TestCase):
    def invoke(self, runner, *args, **env):
        out, err = io.StringIO(), io.StringIO()
        with (patch.dict(os.environ, {"ORCA_TERMINAL_HANDLE": "pane-one"} | env, clear=True),
              patch("fleet.cli.ask.Orca", lambda timeout: Orca(runner, timeout=timeout)),
              redirect_stdout(out), redirect_stderr(err)):
            code = main(["ask", *args])
        return code, out.getvalue(), err.getvalue()

    def test_a_terminal_without_a_binding_cannot_send(self):
        for args in (["Merge?"], ["--issue", "13", "Merge?"]):
            runner = Runner()
            code, _, error = self.invoke(runner, *args)
            self.assertEqual((code, runner.calls), (1, []))
            self.assertIn("lease", error)

    def managed(self):
        database = os.path.join(self.enterContext(tempfile.TemporaryDirectory()), "project.sqlite3")
        session = LeaseSession("ctx_one", "pane-one", "mac", "", "codex/gpt/medium", "normal")
        with open_project(database) as store:
            store.open_lease(13, "coder", repository="example/project", stage="Fixing", session=session)
        return {"FLEET_DB": database, "FLEET_ISSUE": "13", "FLEET_ROLE": "coder", "FLEET_DISPATCH_ID": "ctx_one"}

    def test_sends_the_question_to_the_orchestrator(self):
        runner = Runner(ok({"messageId": "msg_1"}))
        code, out, err = self.invoke(runner, "Merge", "the", "base?", **self.managed())
        self.assertEqual((code, err, json.loads(out)), (0, "", {"messageId": "msg_1", "next": WAIT}))
        self.assertEqual(runner.calls, [["orca", "orchestration", "ask", "--from", "pane-one",
                                         "--question", "#13: Merge the base?", "--json"]])

    def test_a_launched_session_asks_the_loop_run(self):
        runner = Runner(ok({"messageId": "msg_1"}))
        self.assertEqual(self.invoke(runner, "Merge?", FLEET_RUN="run_fleet", **self.managed())[0], 0)
        self.assertEqual(runner.calls[0][1:5], ["orchestration", "send", "--to", "run:run_fleet"])

    def test_an_orca_failure_is_reported(self):
        runner = Runner((1, json.dumps({"ok": False, "error": "no run"})))
        code, _, err = self.invoke(runner, "Anything?", **self.managed())
        self.assertEqual(code, 1)
        self.assertIn("no run", err)

    def test_needs_a_session_terminal(self):
        runner = Runner()
        code, _, err = self.invoke(runner, "Anything?", ORCA_TERMINAL_HANDLE="")
        self.assertEqual((code, runner.calls), (1, []))

    def test_asking_renews_the_askers_lease(self):
        database = os.path.join(self.enterContext(tempfile.TemporaryDirectory()), "project.sqlite3")
        session = LeaseSession("ctx_one", "pane-one", "mac", "", "codex/gpt/medium", "normal")
        with open_project(database, clock=lambda: 1000) as store:
            store.open_lease(13, "coder", repository="example/project", stage="Fixing", session=session)
            store.mark_prompted(13, "coder")
        env = {"FLEET_DB": database, "FLEET_ISSUE": "13", "FLEET_ROLE": "coder", "FLEET_DISPATCH_ID": "ctx_one"}
        code, out, err = self.invoke(Runner(ok({"messageId": "msg_1"})), "Merge?", **env)
        self.assertEqual((code, err), (0, ""))
        self.assertIn("Keep this session", json.loads(out)["next"])
        with open_project(database) as store:
            [lease] = store.list_leases()
        self.assertGreater(lease.updated_at, 1000)
        self.assertIsNone(lease.prompted_at)

    def test_a_local_question_waits_in_the_project_store_from_before_it_is_sent(self):
        database = os.path.join(self.enterContext(tempfile.TemporaryDirectory()), "project.sqlite3")
        session = LeaseSession("ctx_one", "pane-one", "mac", "", "codex/gpt/medium", "normal")
        with open_project(database) as store:
            store.open_lease(13, "coder", repository="example/project", stage="Fixing", session=session)
        env = {"FLEET_DB": database, "FLEET_ISSUE": "13", "FLEET_ROLE": "coder", "FLEET_DISPATCH_ID": "ctx_one"}
        seen = []

        class Watching(Runner):
            def __call__(self, argv, timeout):
                with open_project(database) as store:
                    seen.append(store.waiting_dispatches())
                return super().__call__(argv, timeout)

        self.assertEqual(self.invoke(Watching(ok({"messageId": "msg_1"})), "Merge?", **env)[0], 0)
        self.assertEqual(seen, [{"ctx_one"}])
        with open_project(database) as store:
            self.assertEqual([row["id"] for row in store._connection.execute("SELECT id FROM questions")], ["msg_1"])
        code, _, _ = self.invoke(Runner((1, json.dumps({"ok": False, "error": "no run"}))), "Again?", **env)
        with open_project(database) as store:
            self.assertEqual((code, [row["id"] for row in store._connection.execute("SELECT id FROM questions")]),
                             (1, ["msg_1"]))

    def test_a_send_with_an_unknown_outcome_keeps_the_local_wait(self):
        database = os.path.join(self.enterContext(tempfile.TemporaryDirectory()), "project.sqlite3")
        session = LeaseSession("ctx_one", "pane-one", "mac", "", "codex/gpt/medium", "normal")
        with open_project(database) as store:
            store.open_lease(13, "coder", repository="example/project", stage="Fixing", session=session)
        env = {"FLEET_DB": database, "FLEET_ISSUE": "13", "FLEET_ROLE": "coder", "FLEET_DISPATCH_ID": "ctx_one"}
        code, _, err = self.invoke(Runner(TimeoutError("timed out after 10 s")), "Merge?", **env)
        self.assertEqual(code, 1)
        self.assertIn("timed out", err)
        with open_project(database) as store:
            self.assertEqual(store.waiting_dispatches(), {"ctx_one"})

    def test_an_orphan_cannot_send_a_local_question(self):
        database = os.path.join(self.enterContext(tempfile.TemporaryDirectory()), "project.sqlite3")
        env = {"FLEET_DB": database, "FLEET_ISSUE": "13", "FLEET_ROLE": "coder", "FLEET_DISPATCH_ID": "ctx_one"}
        runner = Runner(ok({"messageId": "msg_1"}))
        code, out, err = self.invoke(runner, "Merge?", **env)
        self.assertEqual((code, out, runner.calls), (1, "", []))
        self.assertIn("lease", err)

    def test_a_remote_question_renews_the_lease_through_the_tracking_api(self):
        env = {"FLEET_DB": "", "FLEET_REPO": "example/project", "FLEET_ISSUE": "13", "FLEET_ROLE": "coder",
               "FLEET_DISPATCH_ID": "ctx_one", "FLEET_API_URL": "https://tracking.example",
               "FLEET_API_TOKEN": "test-token"}
        with patch("fleet.cli.track.urlopen") as open_url:
            open_url.return_value.__enter__.side_effect = lambda: io.StringIO('{"open": true}')
            code, _, err = self.invoke(Runner(ok({"messageId": "msg_1"})), "Merge?", **env)
        self.assertEqual((code, err), (0, ""))
        request = open_url.call_args.args[0]
        self.assertEqual(request.full_url, "https://tracking.example/api/leases?repo=example%2Fproject&number=13")
        self.assertEqual(json.loads(request.data),
                         {"action": "update", "role": "coder", "dispatch": "ctx_one", "terminal": "pane-one"})

    def remote(self, runner, replies):
        env = {"FLEET_DB": "", "FLEET_REPO": "example/project", "FLEET_ISSUE": "13", "FLEET_ROLE": "coder",
               "FLEET_DISPATCH_ID": "ctx_one", "FLEET_API_URL": "https://tracking.example",
               "FLEET_API_TOKEN": "test-token"}
        events = []

        def answer(request, timeout):
            body = json.loads(request.data)
            events.append(("tracking", body))
            reply = replies.pop(0) if body["action"] == "ask" else {}
            if isinstance(reply, Exception):
                raise reply
            return io.BytesIO(json.dumps(reply).encode())

        class Recording(type(runner)):
            def __call__(self, argv, timeout):
                events.append(("orca", argv[2]))
                return super().__call__(argv, timeout)

        runner.__class__ = Recording
        with patch("fleet.cli.track.urlopen", answer), patch("fleet.cli.ask.WAKE_POLL", 0):
            code, out, err = self.invoke(runner, "Merge?", **env)
        return code, err, events

    def test_a_remote_question_registers_its_wait_through_tracking_before_the_mail_is_sent(self):
        code, err, events = self.remote(Runner(ok({"messageId": "msg_1"})), [{"open": None}, {"open": True}])
        self.assertEqual((code, err), (0, ""))
        kinds = [kind if kind == "orca" else body["action"] for kind, body in events]
        self.assertEqual(kinds, ["ask", "ask", "orca", "asked", "update"])
        pending = events[0][1]["question"]
        self.assertTrue(pending.startswith("ask:"))
        self.assertEqual(events[0][1], {"action": "ask", "role": "coder", "dispatch": "ctx_one",
                                        "terminal": "pane-one", "question": pending})
        self.assertEqual(events[3][1]["sent"], "msg_1")

    def test_a_remote_question_that_cannot_register_is_not_sent(self):
        from urllib.error import URLError
        runner = Runner(ok({"messageId": "msg_1"}))
        code, err, events = self.remote(runner, [URLError("refused")])
        self.assertEqual(code, 1)
        self.assertIn("tracking API unavailable", err)
        self.assertFalse(any(kind == "orca" for kind, _ in events))

    def test_a_refused_remote_send_drops_its_pending_wait(self):
        code, _, events = self.remote(Runner((1, json.dumps({"ok": False, "error": "no run"}))), [{"open": True}])
        self.assertEqual(code, 1)
        self.assertEqual(events[-1][1] | {"question": None},
                         {"action": "asked", "role": "coder", "dispatch": "ctx_one", "terminal": "pane-one",
                          "question": None, "sent": None})

    def test_a_managed_remote_ask_sends_nothing_without_an_affirmative_registration(self):
        conflict = HTTPError("u", 409, "Conflict", Message(), io.BytesIO(b'{"error": "moved"}'))
        self.addCleanup(conflict.close)
        for replies in ([{"open": False}], [conflict]):
            with self.subTest(replies=replies):
                code, err, events = self.remote(Runner(ok({"messageId": "msg_1"})), replies)
                self.assertEqual(code, 1)
                self.assertFalse(any(kind == "orca" for kind, _ in events))

    def test_a_managed_remote_ask_without_tracking_settings_sends_nothing(self):
        env = {"FLEET_DB": "", "FLEET_ISSUE": "13", "FLEET_ROLE": "coder", "FLEET_DISPATCH_ID": "ctx_one"}
        runner = Runner(ok({"messageId": "msg_1"}))
        code, _, err = self.invoke(runner, "Merge?", **env)
        self.assertEqual((code, runner.calls), (1, []))
        self.assertIn("nothing was sent", err)

    def test_a_managed_remote_ask_from_another_terminal_sends_nothing(self):
        env = {"FLEET_DB": "", "FLEET_REPO": "example/project", "FLEET_ISSUE": "13", "FLEET_ROLE": "coder",
               "FLEET_DISPATCH_ID": "ctx_one", "FLEET_API_URL": "https://tracking.example", "FLEET_API_TOKEN": "t"}
        runner = Runner(ok({"messageId": "msg_1"}))
        with patch("fleet.cli.track.urlopen") as open_url:
            code, _, err = self.invoke(runner, "Merge?", "--from", "pane-two", **env)
        self.assertEqual((code, runner.calls, open_url.called), (1, [], False))
        self.assertIn("own session's terminal", err)

    def findings(self, runner, comments, *, issue_error=None, env=None):
        issue = {"side_effect": issue_error} if issue_error else {"return_value": {"comments": comments}}
        with patch("fleet.cli.ask.decision_issue", **issue):
            return self.invoke(runner, "--findings", "Cause", "and", "scope",
                               **{"FLEET_RUN": "run_fleet", "FLEET_REPO": "example/project"} | (env or self.managed()))

    def retry(self, runner):
        [call] = runner.calls
        return call[call.index("--retry-request") + 1]

    def test_findings_reuse_one_request_until_the_next_ruling(self):
        ruling = {"id": 5, "body": "Ruling: run probe A.", "author_association": "OWNER",
                  "created_at": "2026-12-10T10:00:00Z"}
        requests = []
        for comments in ([], [], [ruling]):
            runner = Runner(ok({"messageId": "msg_1"}))
            code, out, err = self.findings(runner, comments)
            self.assertEqual((code, err), (0, ""))
            self.assertIn("An answer alone does not authorize edits", json.loads(out)["next"])
            self.assertIn("#13: Cause and scope", runner.calls[0])
            requests.append(self.retry(runner))
        self.assertEqual(requests[0], requests[1])
        self.assertNotEqual(requests[0], requests[2])

    def test_reworded_findings_are_not_sent_twice(self):
        env = self.managed()
        mismatch = json.dumps({"ok": False, "error": {"code": "request_mismatch", "message": "different input"}})
        code, out, err = self.findings(Runner((1, mismatch)), [], env=env)
        self.assertEqual((code, err), (0, ""))
        self.assertIn("already sent", json.loads(out)["next"])
        with open_project(env["FLEET_DB"]) as store:
            self.assertEqual(store.waiting_dispatches(), set())

    def test_findings_are_not_sent_without_a_fresh_issue(self):
        from fleet.cli.track import TrackingError
        runner = Runner(ok({"messageId": "msg_1"}))
        code, _, err = self.findings(runner, [], issue_error=TrackingError("tracking has no fresh issue data"))
        self.assertEqual((code, runner.calls), (1, []))
        self.assertIn("no fresh issue data", err)

    def test_a_plain_question_is_never_replayed(self):
        runner = Runner(ok({"messageId": "msg_1"}))
        self.assertEqual(self.invoke(runner, "Merge?", FLEET_RUN="run_fleet", **self.managed())[0], 0)
        self.assertNotIn("--retry-request", runner.calls[0])
