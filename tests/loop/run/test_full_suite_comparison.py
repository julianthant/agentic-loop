import json
from time import monotonic, sleep

from fleet.loop.run.full_suite import FullSuite
from tests.loop.run.test_full_suite import REPO, RunnerFixture


REPORT = """import json, os, sys
from pathlib import Path

config = json.loads(Path("mode").read_text())
sha = sys.argv[sys.argv.index("--sha") + 1]
manifest = os.environ.get("FLEET_RERUN_FILES")
if manifest:
    paths = json.loads(Path(manifest).read_text())
    assert paths == config.get("targets"), paths
    with Path(".git/confirmations").open("a") as log:
        log.write(sha + "\\n")
    results = config.get("retry", config["initial"])
    if config.get("targeted"):
        results = {path: results[path] for path in paths}
else:
    results = config["initial"]
files = [{"path": path, "status": "fail" if error else "pass", "error": error}
         for path, error in results.items()]
Path(os.environ["FLEET_RESULT_FILE"]).write_text(json.dumps({"files": files}))
sys.exit(int(any(results.values())))
"""


class FullSuiteComparisonTest(RunnerFixture):
    def setUp(self):
        super().setUp()
        (self.origin / "suite.py").write_text(REPORT)
        self.confirmations = self.dir / "checkout" / ".git" / "confirmations"

    def report(self, initial, *, targets=None, retry=None, targeted=False):
        mode = {"initial": initial, "targets": targets, "targeted": targeted}
        if retry is not None:
            mode["retry"] = retry
        return self.commit(json.dumps(mode))[0]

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
