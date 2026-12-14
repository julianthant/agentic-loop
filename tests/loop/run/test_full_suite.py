import base64
import hashlib
import io
import json
import os
import sys
import textwrap
import zlib
from contextlib import redirect_stderr, redirect_stdout
from fcntl import LOCK_EX, flock
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from time import monotonic, sleep, time
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from fleet.cli import main
from fleet.github.checkout import git
from fleet.loop.run import Project
from fleet.loop.run.full_suite import FullSuite
from fleet.loop.run.inputs import TrackingClient
from fleet.loop.run.jobs import Jobs
from fleet.orca import OrcaError
from fleet.orca.adapter import _read_receipt
from fleet.store.accounts import AccountsStore
from fleet.tracking.api import Project as TrackedProject, Tracking, make_server
from tests.tracking.api.test_api import FakePoller

REPO = "example-org/example-app"
SUITE = """import json, os, random, string, sys, time
from pathlib import Path
sha = sys.argv[sys.argv.index("--sha") + 1]
mode = Path("mode").read_text()
print("running", sha)
while mode == "wait" and Path("mode").exists() and not Path(os.environ["GO_FILE"]).exists():
    time.sleep(0.02)
if mode == "boom":
    sys.exit(3)
if mode == "hang":
    time.sleep(60)
red = mode == "red"
files = [{"path": "tests/a", "status": "pass", "error": None},
         {"path": "tests/b", "status": "fail" if red else "pass", "error": "b is broken" if red else None}]
if mode == "large":
    rng = random.Random(7)
    files = [{"path": f"tests/{i}", "status": "fail",
              "error": "".join(rng.choices(string.ascii_letters, k=1000)) + f"雪{i}"} for i in range(1101)]
    print("雪" * 1_700_000 + "x" * 3_400_000 + "END")
Path(os.environ["FLEET_RESULT_FILE"]).write_text(json.dumps(
    {"files": files} if not mode.startswith("{") else json.loads(mode)))
sys.exit(1 if red or mode == "large" else 0)
"""


class LocalHost:
    def __init__(self):
        self.down = False
        self.lose_start = False

    def terminal_output(self, argv, timeout):
        if self.down:
            raise OrcaError("host is down")
        output = io.StringIO()
        with patch.object(sys, "argv", ["-c", *argv[3:]]), redirect_stdout(output):
            exec(argv[3], {"__name__": "host"})
        if self.lose_start and argv[4] == "step":
            self.lose_start = False
            self.down = True
            raise OrcaError("start receipt lost")
        data = output.getvalue().encode()
        chunks = textwrap.wrap(base64.b64encode(zlib.compress(data)).decode(), 48)
        lines = [f"nonce {chunk}" for chunk in chunks] + [f"nonce END 0 {hashlib.sha256(data).hexdigest()}"]
        return _read_receipt(lines[-5000:], "nonce")


class RunnerFixture(TestCase):
    def setUp(self):
        self.dir = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.go = self.dir / "go"
        self.enterContext(patch.dict(os.environ, {"GO_FILE": str(self.go)}))
        for name in ("ORCA_TERMINAL_HANDLE", "FLEET_API_TOKEN", "FLEET_ROLE"):
            os.environ.pop(name, None)
        self.addCleanup(self.drain)
        self.origin = self.dir / "origin"
        self.origin.mkdir()
        self.git(self.origin, "init", "-q", "-b", "main")
        (self.origin / "suite.py").write_text(SUITE)
        self.heads = {}
        self.git(self.dir, "clone", "-q", str(self.commit("green")[1]), "checkout")
        self.write_config(self.dir / "checkout")
        database = self.dir / "project.sqlite3"
        tracking = Tracking({REPO: TrackedProject(database)}, FakePoller(), accounts_database=self.dir / "accounts.sqlite3")
        server = self.enterContext(make_server(("127.0.0.1", 0), tracking))
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.url = f"http://127.0.0.1:{server.server_port}"
        os.environ["FLEET_API_URL"] = self.url
        client = TrackingClient(self.url)
        client.heads = lambda repo: self.heads
        client.issues = lambda repo: []
        self.logs = []
        self.jobs = Jobs()
        self.addCleanup(self.jobs.wait, 5)
        self.host = LocalHost()
        self.loop = SimpleNamespace(paused=False, jobs=self.jobs, tracking=client, clock=time, log=self.logs.append,
                                    orcas={}, local_host="local", accounts=AccountsStore(self.dir / "accounts.sqlite3"),
                                    machine={"hosts": {"wsl": {"environment": "runner"}}})
        self.suite = FullSuite(self.loop, connect=lambda environment: self.host)
        self.project = Project(REPO, self.dir, database, "main", {})

    def drain(self):
        self.go.touch()
        alive = self.dir / "checkout" / ".git" / "fleet-runner" / "alive"
        if alive.exists():
            with alive.open("a") as lock:
                flock(lock, LOCK_EX)

    def git(self, path, *args):
        code, out = git(path, *args)
        self.assertEqual(code, 0, out)
        return out

    def commit(self, mode):
        (self.origin / "mode").write_text(mode)
        self.git(self.origin, "add", "-A")
        self.git(self.origin, "-c", "user.name=test", "-c", "user.email=test", "-c", "commit.gpgsign=false",
                 "commit", "-q", "--allow-empty", "-m", mode)
        sha = self.git(self.origin, "rev-parse", "HEAD")
        self.heads.update(main=sha, staging=sha)
        return sha, self.origin

    def write_config(self, checkout, suite=True):
        command = json.dumps([sys.executable, "suite.py"])
        (self.dir / "fleet.toml").write_text(
            f'repository = "{REPO}"\nboard = 1\nbase_branch = "main"\ntask_ci_workflow = "ci.yml"\n'
            'release_workflow = "ci.yml"\nstaging_branch = "staging"\nproduction_branch = "main"\n'
            + (f"[full_suite]\ncommand = {command}\n" if suite else "")
            + f"[hosts.wsl]\ncheckout = {json.dumps(str(checkout))}\n")

    def check(self):
        self.suite.check(self.project)
        self.jobs.wait(10)
        return [record["state"] for record in self.jobs.take_results()]

    def runs(self):
        return self.loop.tracking._send("GET", "runner", {"repo": REPO})["runs"]

    def run_until(self, count):
        deadline = monotonic() + 20
        while len(self.runs()) < count:
            self.assertLess(monotonic(), deadline, self.check())
            self.check()
            sleep(0.05)
        return self.runs()[0]

    def cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(["runner", *args, "--repo", REPO])
        return code, out.getvalue() + err.getvalue()

class FullSuiteTest(RunnerFixture):
    def test_a_green_head_is_recorded_once_with_its_log(self):
        sha = self.heads["main"]
        run = self.run_until(1)
        self.assertEqual((run["sha"], run["outcome"], run["red"]), (sha, "pass", []))
        self.assertEqual(self.check(), [])
        self.assertEqual(len(self.runs()), 1)
        self.assertEqual(self.cli("log", "--sha", sha[:7]), (0, f"running {sha}\n"))

    def test_a_red_head_records_each_red_file_and_prints_it(self):
        sha, _ = self.commit("red")
        run = self.run_until(1)
        self.assertEqual((run["outcome"], run["red"]), ("fail", [{"path": "tests/b", "error": "b is broken"}]))
        code, text = self.cli("errors")
        self.assertEqual(code, 0)
        self.assertEqual(text, f"full suite {sha[:7]}: fail, 1 red\n\ntests/b\n  b is broken\n")

    def test_a_confirmed_red_run_reaches_bug_filing(self):
        self.commit("red")
        self.run_until(1)
        self.check()
        self.assertEqual(len(self.logs), 1)
        self.assertIn("'Milestone:' is empty", self.logs[0])

    def test_another_exit_code_is_not_run(self):
        self.commit("boom")
        run = self.run_until(1)
        self.assertEqual((run["outcome"], run["reason"]), ("not run", "the command could not run (exit 3)"))

    def test_heads_that_arrive_during_a_run_are_skipped_to_the_newest(self):
        first, _ = self.commit("wait")
        self.assertEqual(self.check(), [f"running {first[:7]}"])
        self.commit("green")
        newest, _ = self.commit("red")
        self.assertEqual(self.check(), [f"running {first[:7]}"])
        self.go.touch()
        self.run_until(2)
        self.assertEqual([run["sha"] for run in self.runs()], [newest, first])

    def test_a_staging_only_change_does_not_start_a_run(self):
        integration = self.heads["main"]
        self.run_until(1)
        staging, _ = self.commit("red")
        self.heads.update(main=integration, staging=staging)
        self.assertEqual(self.check(), [])
        self.assertEqual([run["sha"] for run in self.runs()], [integration])
        next_integration, _ = self.commit("green")
        self.heads["staging"] = staging
        self.assertEqual(self.run_until(2)["sha"], next_integration)

    def test_a_down_host_is_recorded_and_not_retried_for_the_same_head(self):
        self.host.down = True
        self.check()
        self.check()
        [run] = self.runs()
        self.assertEqual((run["outcome"], run["log"]), ("not run", None))
        self.assertIn("host is down", run["reason"])
        code, text = self.cli("log")
        self.assertEqual(code, 1)
        self.assertIn("no log", text)

    def test_a_host_lost_during_a_run_keeps_the_run_until_its_deadline(self):
        sha, _ = self.commit("wait")
        started = time()
        self.loop.clock = lambda: started
        self.check()
        self.host.down = True
        self.assertIn("waiting", self.check()[0])
        self.assertEqual(self.runs(), [])
        self.loop.clock = lambda: started + 7200
        self.check()
        self.assertEqual([(run["sha"], run["outcome"]) for run in self.runs()], [(sha, "not run")])
        self.assertEqual(self.runs()[0]["duration"], 7200)

    def test_an_expired_run_with_a_lost_start_receipt_cannot_record_twice_after_restart(self):
        first, _ = self.commit("wait")
        self.host.lose_start = True
        started = time()
        self.loop.clock = lambda: started
        self.check()
        self.assertEqual(self.runs(), [])
        self.suite = FullSuite(self.loop, connect=lambda environment: self.host)
        skipped, _ = self.commit("red")
        self.loop.clock = lambda: started + 7200
        self.check()
        self.assertEqual([(run["sha"], run["outcome"]) for run in self.runs()], [(first, "not run")])
        self.assertEqual(self.runs()[0]["duration"], 7200)
        self.host.down = False
        self.assertIn("still occupied", self.check()[0])
        newest, _ = self.commit("green")
        self.go.touch()
        self.drain()
        self.run_until(2)
        self.assertNotIn(skipped, [run["sha"] for run in self.runs()])
        self.check()
        self.assertEqual([(run["sha"], run["outcome"]) for run in self.runs()],
                         [(newest, "pass"), (first, "not run")])

    def reserve(self, sha):
        started = time()
        run = {"id": "a" * 32, "sha": sha, "started_at": started, "deadline": started + 4200}
        self.loop.tracking._send("POST", "runner", {"repo": REPO}, {"reserve": run})
        return run

    def host_step(self, run):
        request = run | {"command": [sys.executable, "suite.py"], "limit": 60}
        return self.suite._call(self.host, "step", str(self.dir / "checkout"), request)

    def test_restart_after_reserving_but_before_dispatch_skips_the_expired_head(self):
        first, _ = self.commit("wait")
        run = self.reserve(first)
        latest, _ = self.commit("red")
        self.suite = FullSuite(self.loop, connect=lambda environment: self.host)
        self.loop.clock = lambda: run["deadline"]
        self.check()
        [expired] = self.runs()
        self.assertEqual((expired["sha"], expired["outcome"], expired["duration"]), (first, "not run", 4200))
        self.assertFalse((self.dir / "checkout" / ".git" / "fleet-runner" / "job.json").exists())
        self.assertEqual(self.run_until(2)["sha"], latest)

    def test_an_occupied_checkout_does_not_keep_an_expired_reservation_pending(self):
        occupied, _ = self.commit("wait")
        self.assertEqual(self.host_step({"id": "b" * 32, "sha": occupied, "deadline": time() + 60})["state"],
                         "running")
        pending, _ = self.commit("green")
        run = self.reserve(pending)
        self.assertIn("still occupied", self.check()[0])
        latest, _ = self.commit("red")
        self.loop.clock = lambda: run["deadline"]
        self.check()
        [expired] = self.runs()
        self.assertEqual((expired["sha"], expired["outcome"], expired["duration"]), (pending, "not run", 4200))
        self.assertIn("still occupied", self.check()[0])
        self.drain()
        self.assertEqual(self.run_until(2)["sha"], latest)

    def test_an_expired_reservation_can_collect_a_completed_receipt(self):
        run = self.reserve(self.heads["main"])
        self.assertEqual(self.host_step(run)["state"], "running")
        self.drain()
        self.loop.clock = lambda: run["deadline"]
        self.check()
        [result] = self.runs()
        self.assertEqual((result["sha"], result["outcome"]), (run["sha"], "pass"))
        self.assertLess(result["duration"], 4200)

    def test_an_expired_reservation_records_elapsed_time_if_its_job_is_still_running(self):
        sha, _ = self.commit("wait")
        run = self.reserve(sha)
        self.assertEqual(self.host_step(run)["state"], "running")
        self.loop.clock = lambda: run["deadline"]
        self.check()
        [expired] = self.runs()
        self.assertEqual((expired["outcome"], expired["duration"]), ("not run", 4200))
        self.assertIn("did not stop", expired["reason"])

    def test_the_host_refuses_a_launch_delivered_after_its_deadline(self):
        sha, _ = self.commit("wait")
        run = {"id": "a" * 32, "sha": sha, "deadline": time() - 1}
        self.assertEqual(self.host_step(run), {"state": "expired"})
        self.assertFalse((self.dir / "checkout" / ".git" / "fleet-runner" / "job.json").exists())

    def test_large_red_results_and_logs_survive_both_transports(self):
        sha, _ = self.commit("large")
        run = self.run_until(1)
        self.assertEqual(run["outcome"], "fail")
        self.assertEqual(len(run["red"]), 1101)
        self.assertEqual(len(run["red"][0]["error"]), 1002)
        self.assertEqual(run["red"][-1]["path"], "tests/1100")
        self.assertTrue(run["red"][-1]["error"].endswith("雪1100"))
        code, errors = self.cli("errors")
        self.assertEqual(code, 0)
        self.assertIn(run["red"][-1]["error"], errors)
        code, log = self.cli("log")
        self.assertEqual(code, 0)
        self.assertTrue(log == f"running {sha}\n" + "雪" * 1_700_000 + "x" * 3_400_000 + "END\n")

    def test_local_mapping_cannot_start_the_suite(self):
        self.loop.machine["hosts"]["wsl"]["environment"] = "local"
        self.suite = FullSuite(self.loop, connect=lambda environment: self.fail("must not connect locally"))
        self.check()
        self.assertEqual(self.runs()[0]["outcome"], "not run")
        self.assertIn("paired", self.runs()[0]["reason"])

    def test_a_dirty_tracked_file_prevents_the_command(self):
        checkout = self.dir / "checkout"
        (checkout / "suite.py").write_text("raise AssertionError('dirty suite executed')")
        self.commit("red")
        run = self.run_until(1)
        self.assertEqual(run["outcome"], "not run")
        self.assertIn("dirty", run["reason"])
        _, log = self.cli("log")
        self.assertNotIn("dirty suite executed", log)
        self.assertEqual((checkout / "suite.py").read_text(), "raise AssertionError('dirty suite executed')")

    def test_checkout_preserves_an_ignored_file_that_becomes_tracked(self):
        checkout = self.dir / "checkout"
        (checkout / ".git" / "info" / "exclude").write_text("local.txt\n")
        local = checkout / "local.txt"
        local.write_text("keep this local content\n")
        self.assertEqual(self.git(checkout, "status", "--porcelain"), "")
        (self.origin / "local.txt").write_text("versioned content\n")
        self.commit("green")
        run = self.run_until(1)
        self.assertEqual(run["outcome"], "not run")
        self.assertEqual(local.read_text(), "keep this local content\n")
        self.assertNotIn("running", self.cli("log")[1])

    def test_invalid_pass_rows_and_non_lists_are_not_run(self):
        for files in ({}, "", [{"status": "pass"}], [{"path": "test", "status": "pass", "error": 5}]):
            with self.subTest(files=files):
                sha, _ = self.commit(json.dumps({"files": files}))
                run = self.run_until(len(self.runs()) + 1)
                self.assertEqual((run["sha"], run["outcome"]), (sha, "not run"))
                self.assertIn("without a valid result file", run["reason"])

    def test_a_missing_checkout_is_not_run(self):
        self.write_config(self.dir / "absent")
        self.check()
        self.assertEqual(self.runs()[0]["reason"], "the runner checkout is missing")

    def test_a_run_past_its_time_limit_is_stopped(self):
        sha, _ = self.commit("hang")
        checkout = str(self.dir / "checkout")
        request = {"id": "a" * 32, "sha": sha, "command": [sys.executable, "suite.py"], "limit": 2,
                   "deadline": time() + 30}
        deadline = monotonic() + 20
        while (reply := self.suite._call(self.host, "step", checkout, request))["state"] == "running":
            self.assertLess(monotonic(), deadline)
            sleep(0.05)
        self.assertIn("exceeded the time limit", reply["done"]["reason"])

    def test_a_project_without_the_table_gets_no_run(self):
        self.write_config(self.dir / "checkout", suite=False)
        self.assertEqual(self.check(), [])
        self.assertEqual(self.runs(), [])
