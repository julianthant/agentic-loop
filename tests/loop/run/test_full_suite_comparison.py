import json
from time import monotonic, sleep, time
from unittest.mock import patch

from fleet.loop.run.full_suite import FullSuite
from fleet.loop.run.jobs import Jobs
from fleet.orca import OrcaError
from fleet.store.run_breaker import pending_wakes
from tests.loop.run.test_full_suite import REPO, SUITE, RunnerFixture
from tests.tracking.supervise.test_supervise import Orca as TerminalOrca


REPORT = """import json, os, sys
from pathlib import Path

config = json.loads(Path("mode").read_text())
sha = sys.argv[sys.argv.index("--sha") + 1]
manifest = os.environ.get("FLEET_RERUN_FILES")
if manifest:
    paths = json.loads(Path(manifest).read_text())
    assert paths == config.get("targets"), paths
    print("confirming", sha)
    with Path(".git/confirmations").open("a") as log:
        log.write(sha + "\\n")
    if config.get("retry_exit"):
        sys.exit(config["retry_exit"])
    results = config.get("retry", config["initial"])
    if config.get("targeted"):
        results = {path: results[path] for path in paths}
else:
    results = config["initial"]
files = [{"path": path, "status": "fail" if error else "pass", "error": error}
         for path, error in results.items()]
if not manifest:
    files.extend(config.get("duplicate_rows", []))
Path(os.environ["FLEET_RESULT_FILE"]).write_text(json.dumps({"files": files}))
sys.exit(int(any(row["status"] == "fail" for row in files)))
"""


class WakeOrca(TerminalOrca):
    def __init__(self, *, lose_reply=False, refuse=False):
        super().__init__()
        self.lose_reply = lose_reply
        self.refuse = refuse
        self.deliveries = []
        self.requests = {}

    def call(self, *args, timeout=None):
        if args[:2] == ("orchestration", "request-show"):
            if args[3] in self.requests:
                return {"state": "completed", "method": "terminal.send", "receipt": self.accepted()}
            return {"state": "absent"}
        if args[:2] != ("terminal", "send"):
            return super().call(*args, timeout=timeout)
        self.record("call", args=args)
        terminal, text = args[3], args[5]
        request = args[args.index("--retry-request") + 1]
        if request in self.requests:
            if self.requests[request] != (terminal, text):
                raise OrcaError("request payload changed", code="request_mismatch")
            return self.accepted()
        if self.refuse:
            self.refuse = False
            raise OrcaError("wake send failed", code="terminal_not_writable")
        self.requests[request] = terminal, text
        self.deliveries.append((terminal, text))
        if self.lose_reply:
            self.lose_reply = False
            raise OrcaError("wake was delivered but its reply was lost")
        return self.accepted()

    @staticmethod
    def accepted():
        return {"send": {"accepted": True}}


class FullSuiteComparisonTest(RunnerFixture):
    def setUp(self):
        super().setUp()
        (self.origin / "suite.py").write_text(REPORT)
        self.confirmations = self.dir / "checkout" / ".git" / "confirmations"

    def report(self, initial, *, targets=None, **options):
        mode = {"initial": initial, "targets": targets} | options
        return self.commit(json.dumps(mode))[0]

    def test_unreachable_host_wakes_the_orchestrator_once_and_then_clears(self):
        terminal = WakeOrca()
        terminal.titles["other-tab"] = "fleet loop"
        self.loop.orcas["local"] = terminal
        self.host.down = True
        run = self.run_until(1)
        self.assertEqual(run["outcome"], "not run")
        self.check()
        self.check()
        state = {"repo": REPO, "state": "1"}
        reason = "the full suite could not run because the runner host is unreachable"
        self.assertEqual(self.loop.tracking._send("GET", "runner", state)["breaker"], {"reason": reason})
        self.assertFalse(any(fields["args"][:2] == ("terminal", "send") for method, fields in terminal.calls
                             if method == "call"))

        terminal.titles["coordinator"] = "orchestrator"
        self.fresh_jobs()
        self.assertIn("failed: RunnerWakeError: no orchestrator registered; 1 wake pending", self.check())
        self.assertEqual(len(pending_wakes(self.project.database)), 1)

        terminal.titles["coordinator"] = "app dev-auto orchestrator handoff"
        self.register("coordinator")
        self.fresh_jobs()
        self.check()
        self.check()
        send, = [fields["args"] for method, fields in terminal.calls
                 if method == "call" and fields["args"][:2] == ("terminal", "send")]
        self.assertEqual(send[:7], ("terminal", "send", "--terminal", "coordinator", "--text",
                                    f"Full-suite circuit breaker in {REPO}: {reason}. Run {run['id']} at {run['sha']}.",
                                    "--enter"))
        self.assertEqual(send[7], "--retry-request")

        self.host.down = False
        self.report({"tests/b": None})
        self.assertEqual(self.run_until(2)["outcome"], "pass")
        self.check()
        self.assertNotIn("breaker", self.loop.tracking._send("GET", "runner", state))

    def test_a_delivered_wake_with_a_lost_reply_is_not_delivered_to_the_replacement(self):
        self.assert_lost_reply_settles("replacement")

    def test_a_delivered_wake_with_a_lost_reply_is_not_resent_to_the_same_tab(self):
        self.assert_lost_reply_settles("coordinator")

    def test_a_delivered_wake_with_a_lost_reply_settles_even_without_a_tab(self):
        self.assert_lost_reply_settles(None)

    def register(self, terminal):
        self.loop.accounts.record_check("orchestrator", {"terminal": terminal, "checked_at": time()})

    def fresh_jobs(self):
        self.jobs = self.loop.jobs = Jobs()
        self.suite = FullSuite(self.loop, connect=lambda environment: self.host)

    def assert_lost_reply_settles(self, next_terminal):
        terminal = WakeOrca(lose_reply=True)
        self.loop.orcas["local"] = terminal
        self.host.down = True
        run = self.run_until(1)
        self.check()
        self.register("coordinator")
        self.fresh_jobs()
        self.assertTrue(any("wake was delivered but its reply was lost" in state for state in self.check()))
        self.assertEqual(len(terminal.deliveries), 1)

        self.register(next_terminal)
        self.fresh_jobs()
        self.assertEqual(self.check(), [])
        self.assertEqual(self.check(), [])
        self.assertEqual(len(terminal.deliveries), 1)
        self.assertEqual(sum(fields["args"][:2] == ("terminal", "send") for method, fields in terminal.calls
                             if method == "call"), 1)
        self.assertIn(run["id"], terminal.deliveries[0][1])
        self.assertEqual(pending_wakes(self.project.database), [])

    def test_a_failed_backlog_wake_moves_to_the_replacement_tab(self):
        terminal = WakeOrca(refuse=True)
        self.loop.orcas["local"] = terminal
        self.host.down = True
        first = self.run_until(1)
        self.commit("another head")
        second = self.run_until(2)
        self.check()
        self.register("coordinator")
        self.fresh_jobs()
        self.assertTrue(any("wake send failed" in state for state in self.check()))
        self.assertEqual(self.breaker_wakes(terminal), [])
        self.assertEqual([row["id"] for row in pending_wakes(self.project.database)], [first["id"], second["id"]])

        self.register("replacement")
        self.fresh_jobs()
        self.assertEqual(self.check(), [])
        self.assertEqual(self.check(), [])
        (target, text), = self.breaker_wakes(terminal)
        self.assertEqual(target, "replacement")
        self.assertIn(second["id"], text)
        self.assertIn("1 older trip.", text)
        self.assertEqual(pending_wakes(self.project.database), [])

    @staticmethod
    def breaker_wakes(terminal):
        return [(target, text) for target, text in terminal.deliveries if "circuit breaker" in text]

    def test_a_completed_report_waits_for_the_previous_reports_admission(self):
        with patch("fleet.loop.run.full_suite.file_bugs"):
            green = self.report({"a": None})
            self.run_until(1)
            red = self.report({"a": "regression"}, targets=["a"])
            deadline = monotonic() + 20
            while "waiting: the previous full-suite report is awaiting filing admission" not in self.check():
                self.assertLess(monotonic(), deadline)
                sleep(0.05)
            self.assertEqual([row["sha"] for row in self.runs()], [green])
        diff = self.run_until(2)["comparison"]
        self.assertEqual((diff["base_sha"], diff["newly_red"][0]["first_red_sha"]), (green, red))
        self.assertEqual(diff["newly_red"][0]["last_green_sha"], green)

    def test_first_run_confirms_new_failures_with_unknown_green_baseline(self):
        sha = self.report({"tests/b": "failure", "tests/a": None}, targets=["tests/b"])
        run = self.run_until(1)
        diff = run["comparison"]
        self.assertEqual((diff["base_sha"], diff["still_red"], diff["newly_green"]), (None, [], []))
        self.assertEqual(diff["newly_red"], [{
            "path": "tests/b", "error": "failure", "status": "confirmed",
            "first_red_sha": sha, "last_green_sha": None, "merges": None,
            "rerun": {"status": "fail", "error": "failure"},
        }])
        self.check()
        self.assertEqual(self.confirmations.read_text().splitlines(), [sha])

    def test_compares_completed_runs_and_confirms_only_new_failures_at_the_same_sha(self):
        green = self.report({"a": None, "b": None, "c": "old", "d": "old", "gone": "old"},
                            targets=["c", "d", "gone"])
        self.run_until(1)
        self.commit("invalid report")
        self.assertEqual(self.run_until(2)["outcome"], "not run")
        self.assertIsNone(self.runs()[0]["comparison"])

        self.git(self.origin, "checkout", "-q", "-b", "change")
        self.report({"a": "first", "b": "new", "c": "still", "d": None}, targets=["a", "b"],
                    retry={"a": "again", "b": None}, targeted=True)
        self.git(self.origin, "checkout", "-q", "main")
        self.git(self.origin, "-c", "user.name=test", "-c", "user.email=test", "-c", "commit.gpgsign=false",
                 "merge", "--no-ff", "-qm", "Integrate change", "change")
        sha = self.git(self.origin, "rev-parse", "HEAD")
        self.heads["main"] = sha
        diff = self.run_until(3)["comparison"]
        self.assertEqual(diff["base_sha"], green)
        self.assertEqual(diff["still_red"], [{"path": "c", "error": "still"}])
        self.assertEqual(diff["newly_green"], ["d"])
        self.assertEqual(diff["newly_red"], [
            {"path": "a", "error": "first", "status": "confirmed", "first_red_sha": sha,
             "last_green_sha": green, "merges": [sha], "rerun": {"status": "fail", "error": "again"}},
            {"path": "b", "error": "new", "status": "flaky", "first_red_sha": sha,
             "last_green_sha": green, "merges": [sha], "rerun": {"status": "pass", "error": None}},
        ])
        self.assertEqual(self.confirmations.read_text().splitlines(), [green, sha])

    def test_lost_confirmation_start_receipt_resumes_without_rerunning_again(self):
        sha = self.report({"a": "failure"}, targets=["a"])
        deadline = monotonic() + 20
        while "confirmation" not in self.loop.tracking._send("GET", "runner", {"repo": REPO, "state": "1"}):
            self.assertLess(monotonic(), deadline)
            self.check()
            sleep(0.05)
        self.assertEqual(self.runs(), [])
        self.host.lose_start = True
        self.assertIn("start receipt lost", self.check()[0])
        self.host.down = False
        self.suite = FullSuite(self.loop, connect=lambda environment: self.host)
        entry, = self.run_until(1)["comparison"]["newly_red"]
        self.assertEqual(entry["status"], "confirmed")
        self.assertEqual(self.confirmations.read_text().splitlines(), [sha])

    def test_missing_rerun_file_remains_unconfirmed(self):
        self.report({"new": "initial"}, targets=["new"], retry={"unrelated": None})
        entry, = self.run_until(1)["comparison"]["newly_red"]
        self.assertEqual(entry["status"], "unconfirmed")
        self.assertEqual(entry["rerun"], {"status": "not run", "error": "the rerun did not report this file"})

    def test_only_settled_failures_enter_the_next_comparison(self):
        first = self.report(dict.fromkeys(("flaky", "omitted", "fixed", "still", "recovered", "skipped"), "failure"),
                            targets=["fixed", "flaky", "omitted", "recovered", "skipped", "still"],
                            retry={"flaky": None, "fixed": "failure", "still": "failure", "recovered": None})
        self.run_until(1)
        second = self.report({"flaky": "regression", "omitted": "regression", "fixed": None, "still": "failure",
                              "recovered": None, "skipped": None}, targets=["flaky", "omitted"])
        diff = self.run_until(2)["comparison"]
        self.assertEqual(diff["base_sha"], first)
        self.assertEqual(diff["still_red"], [{"path": "still", "error": "failure"}])
        self.assertEqual(diff["newly_green"], ["fixed"])
        self.assertEqual([(entry["path"], entry["status"], entry["last_green_sha"], entry["first_red_sha"])
                          for entry in diff["newly_red"]],
                         [("flaky", "confirmed", first, second), ("omitted", "confirmed", None, second)])

    def test_failed_confirmation_retries_on_the_next_head_and_keeps_its_log(self):
        first = self.report({"file": "initial"}, targets=["file"], retry_exit=3)
        entry, = self.run_until(1)["comparison"]["newly_red"]
        self.assertEqual(entry["status"], "unconfirmed")
        self.assertEqual(entry["rerun"], {"status": "not run", "error": "the command could not run (exit 3)"})
        receipt = self.loop.tracking._send("GET", "runner", {"repo": REPO, "sha": first, "log": "confirmation"})
        self.assertEqual(receipt["log"], f"confirming {first}\n")
        second = self.report({"file": "next failure"}, targets=["file"])
        entry, = self.run_until(2)["comparison"]["newly_red"]
        self.assertEqual((entry["status"], entry["first_red_sha"]), ("confirmed", second))
        self.assertEqual(self.confirmations.read_text().splitlines(), [first, second])

    def test_duplicate_rows_preserve_the_first_failure_and_confirm_each_path_once(self):
        rows = [
            {"path": "a", "status": "fail", "error": "first a"},
            {"path": "a", "status": "fail", "error": "second a"},
            {"path": "b", "status": "pass", "error": None},
        ]
        sha = self.report({"a": None, "b": "first b"}, targets=["a", "b"], duplicate_rows=rows,
                          targeted=True, retry={"a": "retry a", "b": "retry b"})
        run = self.run_until(1)
        self.assertEqual(run["outcome"], "fail")
        self.assertCountEqual(run["red"], [{"path": "a", "error": "first a"}, {"path": "b", "error": "first b"}])
        self.assertEqual([(entry["path"], entry["status"]) for entry in run["comparison"]["newly_red"]],
                         [("a", "confirmed"), ("b", "confirmed")])
        self.assertEqual(self.confirmations.read_text().splitlines(), [sha])

    def test_a_log_is_read_by_its_run_when_the_commit_was_tested_again(self):
        (self.origin / "suite.py").write_text(SUITE)
        first, _ = self.commit("green")
        older = self.run_until(1)["id"]
        second, _ = self.commit("green")
        middle = self.run_until(2)["id"]
        self.heads["main"] = first
        newest = self.run_until(3)["id"]
        for query, run in (({"sha": first}, newest), ({"run": older}, older)):
            reply = self.loop.tracking._send("GET", "runner", {"repo": REPO, "log": "1"} | query)
            self.assertEqual(reply["run"]["id"], run)
        self.assertEqual(self.cli("log", "--run", middle), (0, f"running {second}\n"))
        self.assertEqual(self.cli("log", "--run", "f" * 32)[0], 1)
        self.assertEqual(self.cli("log", "--run", older, "--sha", first)[0], 1)
