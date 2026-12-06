import io
import json
import os
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

from fleet.cli import main
from fleet.orca import Orca
from tests.orca.test_adapter import Runner, ok


class AskCommandTest(unittest.TestCase):
    def invoke(self, runner, *args, **env):
        out, err = io.StringIO(), io.StringIO()
        with (patch.dict(os.environ, {"ORCA_TERMINAL_HANDLE": "pane-one"} | env, clear=True),
              patch("fleet.cli.ask.Orca", lambda timeout: Orca(runner, timeout=timeout)),
              redirect_stdout(out), redirect_stderr(err)):
            code = main(["ask", *args])
        return code, out.getvalue(), err.getvalue()

    def test_sends_the_question_to_the_orchestrator(self):
        runner = Runner(ok({"messageId": "msg_1"}))
        code, out, err = self.invoke(runner, "Merge", "the", "base?", FLEET_ISSUE="13")
        self.assertEqual((code, err, json.loads(out)), (0, "", {"messageId": "msg_1"}))
        self.assertEqual(runner.calls, [["orca", "orchestration", "ask", "--from", "pane-one",
                                         "--question", "#13: Merge the base?", "--json"]])

    def test_a_launched_session_asks_the_loop_run(self):
        runner = Runner(ok({"messageId": "msg_1"}))
        self.assertEqual(self.invoke(runner, "Merge?", FLEET_RUN="run_fleet")[0], 0)
        self.assertEqual(runner.calls[0][1:5], ["orchestration", "send", "--to", "run:run_fleet"])

    def test_an_orca_failure_is_reported(self):
        runner = Runner((1, json.dumps({"ok": False, "error": "no run"})))
        code, _, err = self.invoke(runner, "Anything?")
        self.assertEqual(code, 1)
        self.assertIn("no run", err)

    def test_needs_a_session_terminal(self):
        runner = Runner()
        code, _, err = self.invoke(runner, "Anything?", ORCA_TERMINAL_HANDLE="")
        self.assertEqual((code, runner.calls), (1, []))
