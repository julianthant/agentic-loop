import io
import os
import shlex
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

from fleet.cli import main, watch
from fleet.orca.fake import FakeOrca

SHA = "abc1234def5678"


def runs(*rows, stale=False):
    return {"stale": stale, "data": {str(n): row for n, row in enumerate(rows)}}


def run(status, conclusion=None, sha=SHA, name="CI"):
    return {"head_sha": sha, "status": status, "conclusion": conclusion, "name": name,
            "html_url": f"https://example.test/{name}"}


class WatchCommandTest(unittest.TestCase):
    def setUp(self):
        self.orca = FakeOrca()
        self.samples = []
        self.sleeps = []

    def invoke(self, *args, **env):
        out, err = io.StringIO(), io.StringIO()
        with (patch.dict(os.environ, {"ORCA_TERMINAL_HANDLE": "pane-one", "FLEET_REPO": "team/project"} | env,
                         clear=True),
              patch("fleet.cli.watch.Orca", lambda timeout: self.orca),
              patch("fleet.cli.watch.api", self.api),
              patch("fleet.cli.watch.sleep", self.sleeps.append),
              redirect_stdout(out), redirect_stderr(err)):
            code = main(["watch", *args])
        return code, out.getvalue(), err.getvalue()

    def api(self, route, **query):
        sample = self.samples.pop(0)
        if isinstance(sample, Exception):
            raise sample
        return sample

    def sent(self):
        return [(fields["terminal"], fields["text"]) for method, fields in self.orca.calls if method == "send_text"]

    def test_ci_watch_returns_at_once_with_a_watcher_terminal(self):
        code, out, _ = self.invoke("ci", SHA)
        self.assertEqual(code, 0)
        [(method, fields)] = self.orca.calls
        self.assertEqual((method, fields["title"], fields["worktree"]), ("open_terminal", "watch ci abc1234", os.getcwd()))
        self.assertEqual(fields["command"], f"{shlex.quote(str(watch.FLEET))} watch --to pane-one --repo team/project "
                                            f"--wait ci {SHA}; exit")
        self.assertEqual(out.strip(), "term_plain_1")

    def test_watcher_texts_one_green_line_when_every_run_completes(self):
        self.samples = [runs(), runs(run("in_progress"), run("completed", "success", name="Other")),
                        runs(run("completed", "success"), run("completed", "skipped", name="Other"),
                             run("queued", sha="ffffffff"))]
        self.assertEqual(self.invoke("--wait", "ci", SHA)[0], 0)
        self.assertEqual(self.sent(), [("pane-one", "CI abc1234: green (2 runs)")])
        self.assertEqual(len(self.sleeps), 2)

    def test_watcher_names_the_failed_runs(self):
        self.samples = [runs(run("completed", "failure"), run("completed", "success", name="Other"))]
        self.invoke("--wait", "ci", SHA)
        self.assertEqual(self.sent(), [("pane-one", "CI abc1234: red: CI failure https://example.test/CI; "
                                                   f"read the first errors with `fleet ci errors {SHA}` and download "
                                                   "a run's artifacts with `fleet ci artifact <run> <name> --to <dir>`")])

    def test_watcher_waits_out_a_stale_sample(self):
        self.samples = [runs(run("completed", "failure"), stale=True), runs(run("completed", "success"))]
        self.invoke("--wait", "ci", SHA)
        self.assertEqual(self.sent(), [("pane-one", "CI abc1234: green (1 runs)")])

    def test_watcher_gives_up_after_the_limit(self):
        self.samples = [runs(run("in_progress"))] * 3
        with patch("fleet.cli.watch.clock", iter([0, 0, 5, watch.CI_LIMIT_SECONDS + 1]).__next__):
            self.invoke("--wait", "ci", SHA)
        self.assertEqual(len(self.sent()), 1)
        self.assertIn("not finished after 3 h", self.sent()[0][1])

    def test_a_timeout_names_the_last_tracking_error(self):
        self.samples = [watch.TrackingError("tracking API unavailable: refused")]
        with patch("fleet.cli.watch.clock", iter([0, 0, watch.CI_LIMIT_SECONDS + 1]).__next__):
            self.invoke("--wait", "ci", SHA)
        self.assertIn("(last read: tracking API unavailable: refused)", self.sent()[0][1])

    def test_the_watcher_gets_this_session_tracking_url(self):
        self.invoke("ci", SHA, FLEET_API_URL="http://tracking.test")
        self.assertTrue(self.orca.calls[0][1]["command"].startswith("env FLEET_API_URL=http://tracking.test "))

    def test_command_watch_runs_the_command_then_reports_its_exit(self):
        code, _, _ = self.invoke("--", "npm", "run", "test it")
        self.assertEqual(code, 0)
        [(_, fields)] = self.orca.calls
        self.assertEqual(fields["command"], f"npm run 'test it'; {shlex.quote(str(watch.FLEET))} watch --to pane-one "
                                            f"--repo team/project --exit-code \"$?\" -- npm run 'test it'")

    def test_command_watcher_texts_one_line_with_the_exit_code(self):
        self.assertEqual(self.invoke("--to", "pane-one", "--exit-code", "2", "--", "npm", "test",
                                     ORCA_TERMINAL_HANDLE="pane-watch")[0], 0)
        self.assertEqual(self.sent(), [("pane-one", "watch: `npm test` exited 2; output in terminal pane-watch")])

    def test_a_watcher_for_a_session_that_is_gone_exits_quietly(self):
        self.orca.fail_next("send_text")
        code, out, err = self.invoke("--exit-code", "0", "--", "true")
        self.assertEqual((code, out, err), (0, "", ""))

    def test_refuses_an_unknown_target(self):
        for target in (["ci", "abc"], ["deploy"], ["--"]):
            with self.subTest(target=target):
                self.assertEqual(self.invoke(*target)[0], 1)
        self.assertEqual(self.orca.calls, [])

    def test_a_subdirectory_opens_the_worktree_and_changes_into_it(self):
        # A temporary checkout, so the test needs neither a git checkout nor a given working directory.
        here = os.path.realpath(self.enterContext(tempfile.TemporaryDirectory()))
        os.makedirs(os.path.join(here, ".git"))
        os.makedirs(os.path.join(here, "tests"))
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(os.path.join(here, "tests"))
        self.invoke("--", "true")
        [(_, fields)] = self.orca.calls
        self.assertEqual(fields["worktree"], here)
        self.assertTrue(fields["command"].startswith(f"cd {shlex.quote(os.path.join(here, 'tests'))} && {{ true; "))
        self.assertTrue(fields["command"].endswith("-- true; }"))
