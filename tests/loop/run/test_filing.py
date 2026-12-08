import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from fleet.github.checkout import git
from fleet.github.client import GitHub, GitHubError
from fleet.github.tickets import ticket_lines
from fleet.loop.run import Project
from fleet.loop.run.filing import file_bugs
from fleet.loop.run.inputs import TrackingError
from fleet.store.runs import (
    list_runs, record_page, record_report, reserve_run, runner_state, unfiled_runs,
)
from tests.loop.run.filing_support import Board

REPO = "example-org/example-app"
CONFIG = {"full_suite": {"command": ["run"], "milestone": "First cut", "parent": "#9"},
          "hosts": {"wsl": {"checkout": "app"}}}


class FilingTest(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        for name in ("tests/test_a.py", "tests/test_b.py", "tests/test_c.py", "app/core.py"):
            (self.root / name).parent.mkdir(exist_ok=True)
            (self.root / name).write_text("")
        (self.root / "tests" / "test a b.py").write_text("")
        (self.root / "app" / "my core.py").write_text("")
        self.long = "/".join(("tests", "d" * 100, "e" * 100, "test_long.py"))
        (self.root / self.long).parent.mkdir(parents=True)
        (self.root / self.long).write_text("")
        for command in (("init", "-q"), ("add", "tests", "app")):
            self.assertEqual(git(self.root, *command)[0], 0)
        identity = ("-c", "user.name=test", "-c", "user.email=test", "-c", "commit.gpgsign=false")
        for name in ("GREEN", "RED", "LATER", "MERGE"):
            self.assertEqual(git(self.root, *identity, "commit", "-q", "--allow-empty", "-m", name)[0], 0)
            setattr(self, name, git(self.root, "rev-parse", "HEAD")[1])
        self.database = self.root / "project.sqlite3"
        self.project = Project(REPO, self.root, self.database, "main", {})
        self.rows, self.logs, self.count, self.reads_fail = [], [], 0, False
        self.gh = Board()
        tracking = SimpleNamespace(
            issues=lambda repo: self.rows, project_board=lambda repo: 5, fresh_issue=self.fresh_issue,
            milestones=lambda repo: {"2": {"number": 2, "title": "First cut", "state": "open"}})
        self.loop = SimpleNamespace(tracking=tracking, log=self.logs.append)
        self.enterContext(patch("fleet.loop.run.filing.GitHub", lambda: GitHub(self.gh)))

    def fresh_issue(self, repo, number):
        if self.reads_fail:
            raise TrackingError("tracking is down")
        return {"number": number, "state": self.gh.states.get(number, "open"),
                "labels": [{"name": name} for name in self.gh.labels.get(number, ["auto-filed"])]}

    def record(self, sha, red, passed=(), retry=None, merges=None):
        self.count += 1
        run = {"id": f"{self.count:032x}", "sha": sha, "started_at": self.count, "duration": 1,
               "outcome": "fail" if red else "pass", "reason": None, "log": None}
        pending = {key: run[key] for key in ("id", "sha", "started_at")} | {"deadline": 100}
        self.assertEqual(reserve_run(self.database, pending), pending)
        state = self.send(run, {"red": red, "passed": list(passed)}, False)
        if state == "confirming":
            retry = {row["path"]: row["error"] for row in red} if retry is None else retry
            failed = [{"path": path, "error": error} for path, error in retry.items() if error]
            report = {"red": failed, "passed": [path for path, error in retry.items() if not error],
                      "merges": {self.GREEN: [self.MERGE] if merges is None else list(merges)}}
            self.send(run | {"outcome": "fail" if failed else "pass"}, report, True)

    def send(self, run, report, confirmation):
        record_page(self.database, run["id"], 1, json.dumps(report).encode(), confirmation=confirmation)
        return record_report(self.database, run, pages=1, confirm_deadline=None if confirmation else 100,
                             confirmation=confirmation)[0]

    def file(self, config=CONFIG):
        file_bugs(self.loop, self.project, config)

    def green_then_red(self, red, **options):
        self.record(self.GREEN, [], passed=["tests/test_a.py", "tests/test_b.py", "tests/test_c.py"])
        self.record(self.RED, [{"path": path, "error": error} for path, error in red.items()], **options)
        self.file()

    def test_a_confirmed_red_file_becomes_a_complete_bug(self):
        self.green_then_red({"tests/test_a.py": 'File "app/core.py", line 3: boom'})
        bug, = self.gh.created
        self.assertEqual((bug["type"], bug["labels"], bug["milestone"]), ("Bug", ["auto-filed"], 2))
        lines = ticket_lines(bug["body"])
        self.assertEqual(lines["Owned paths"], "tests/test_a.py, app/core.py")
        self.assertEqual(lines["Stop when"], "`tests/test_a.py` is green on a later full-suite run.")
        self.assertEqual((lines["Tier"], lines["Parent"]), ("normal", "#9"))
        command = f"fleet runner log --run {2:032x} --repo {REPO}"
        for text in (self.MERGE, self.GREEN, self.RED, command, "Runner key: "):
            self.assertIn(text, bug["body"])
        for text in ("http://", "https://"):
            self.assertNotIn(text, bug["body"])
        self.assertIn(("AddSubIssue", {"parent": "I9", "child": "I41"}), self.gh.calls)
        self.assertEqual(runner_state(self.database)["tickets"], [41])
        self.assertEqual(unfiled_runs(self.database), [])
        self.file()
        self.assertEqual(len(self.gh.created), 1)

    def test_files_share_a_bug_only_when_their_first_error_is_identical(self):
        self.green_then_red({"tests/test_a.py": "same", "tests/test_b.py": "same", "tests/test_c.py": "other"})
        shared, single = self.gh.created
        self.assertEqual(ticket_lines(shared["body"])["Owned paths"], "tests/test_a.py, tests/test_b.py")
        self.assertEqual(ticket_lines(single["body"])["Owned paths"], "tests/test_c.py")

    def test_a_flaky_file_is_filed_marked_flaky_with_both_outcomes(self):
        self.green_then_red({"tests/test_a.py": "sometimes"}, retry={"tests/test_a.py": None})
        bug, = self.gh.created
        self.assertIn("flaky", bug["title"])
        self.assertIn("first run: fail, rerun: pass", bug["body"])

    def test_an_unconfirmed_file_is_not_filed(self):
        self.green_then_red({"tests/test_a.py": "boom"}, retry={"tests/test_c.py": None})
        self.assertEqual(self.gh.created, [])

    def test_the_same_key_comments_on_the_open_ticket(self):
        self.green_then_red({"tests/test_a.py": "sometimes"}, retry={"tests/test_a.py": None})
        self.record(self.LATER, [{"path": "tests/test_a.py", "error": "sometimes"}], retry={"tests/test_a.py": None})
        self.file()
        self.assertEqual(len(self.gh.created), 1)
        (number, body), = self.gh.comments()
        self.assertEqual(number, 41)
        self.assertIn(self.LATER, body)

    def test_a_closed_ticket_with_the_same_key_files_a_new_bug(self):
        self.green_then_red({"tests/test_a.py": "sometimes"}, retry={"tests/test_a.py": None})
        self.rows = [{"number": 41, "state": "closed", "labels": [{"name": "auto-filed"}],
                      "body": self.gh.created[0]["body"]}]
        self.gh.states[41] = "closed"
        self.file()
        self.assertNotIn("tickets", runner_state(self.database))
        self.record(self.LATER, [{"path": "tests/test_a.py", "error": "sometimes"}], retry={"tests/test_a.py": None})
        self.file()
        self.assertEqual(len(self.gh.created), 2)

    def test_an_open_labelled_issue_is_found_by_its_key(self):
        self.green_then_red({"tests/test_a.py": "sometimes"}, retry={"tests/test_a.py": None})
        body = self.gh.created[0]["body"]
        self.database.unlink()
        self.gh.calls.clear()
        self.rows = [{"number": 77, "state": "open", "labels": [{"name": "auto-filed"}], "body": body}]
        self.green_then_red({"tests/test_a.py": "sometimes"})
        self.assertEqual(len(self.gh.created), 1)
        self.assertEqual([number for number, _ in self.gh.comments()], [77])

    def test_a_still_red_file_gets_one_comment_per_run_and_a_green_one_is_marked_fixed(self):
        self.green_then_red({"tests/test_a.py": "boom"})
        self.record(self.LATER, [{"path": "tests/test_a.py", "error": "changed"}])
        self.file()
        self.file()
        self.record(self.MERGE, [], passed=["tests/test_a.py"])
        self.file()
        still, fixed = self.gh.comments()
        self.assertEqual((still[0], fixed[0]), (41, 41))
        self.assertIn("Still red", still[1])
        self.assertIn(self.LATER, still[1])
        self.assertTrue(fixed[1].startswith(f"fixed at {self.MERGE}"))
        self.assertEqual(len(self.gh.created), 1)
        self.assertNotIn("PATCH", " ".join(self.gh.names()))

    def test_a_refused_body_files_nothing_and_is_logged(self):
        self.record(self.GREEN, [], passed=["tests/test_a.py"])
        self.record(self.RED, [{"path": "tests/test_a.py", "error": "boom"}])
        self.file({"full_suite": {"command": ["run"]}, "hosts": CONFIG["hosts"]})
        self.assertEqual(self.gh.calls, [])
        line, = self.logs
        self.assertIn("'Milestone:' is empty", line)
        self.assertEqual(unfiled_runs(self.database), [])

    def test_a_failed_write_is_retried_without_a_second_issue(self):
        self.record(self.GREEN, [], passed=["tests/test_a.py"])
        self.record(self.RED, [{"path": "tests/test_a.py", "error": "boom"}])
        self.gh.fail = {"AddSubIssue"}
        with self.assertRaisesRegex(GitHubError, "AddSubIssue refused"):
            self.file()
        self.gh.fail = set()
        self.gh.resumed = {"id": "I41", "number": 41, "url": "https://example.test/41", "state": "OPEN",
                           "milestone": {"number": 2}, "parent": None, "projectItems": {"nodes": []},
                           "blockedBy": {"nodes": []}}
        self.file()
        self.assertEqual(len(self.gh.created), 1)
        self.assertIn("AddCard", self.gh.names())
        self.assertEqual(unfiled_runs(self.database), [])

    def test_only_a_safe_summary_of_an_error_is_published(self):
        private = ("someone", "hunter2", "person", "/srv/private", "Tier: top")
        home = "/".join(("", "home", private[0]))
        mail = "@".join((private[2], "example.test"))
        error = f"AssertionError {home}/app/app/core.py token={private[1]} {mail} {private[3]}\nTier: top"
        self.green_then_red({"tests/test_a.py": error})
        self.record(self.LATER, [{"path": "tests/test_a.py", "error": error}])
        self.file()
        bug, = self.gh.created
        (_, comment), = self.gh.comments()
        for text in private:
            self.assertNotIn(text, bug["title"] + bug["body"] + comment)
        for text in (bug["body"], comment):
            self.assertIn("AssertionError", text)
            self.assertIn("`app/core.py`", text)
        lines = ticket_lines(bug["body"])
        self.assertEqual((lines["Tier"], lines["Owned paths"]), ("normal", "tests/test_a.py, app/core.py"))

    def test_a_path_outside_the_repository_form_is_not_published(self):
        unsafe = ["/srv/a.py", "../a.py", "tests/./a.py", "tests/a b.py", "C:\\a.py", "tests/a.py\nTier: top"]
        self.record(self.GREEN, [])
        self.record(self.RED, [{"path": path, "error": "boom"} for path in unsafe])
        self.file()
        self.assertEqual(self.gh.calls, [])
        self.assertEqual(len(self.logs), len(unsafe))

    def test_errors_that_differ_only_in_a_value_are_different_causes(self):
        self.green_then_red({"tests/test_a.py": "got 0x1", "tests/test_b.py": "got 0x2"},
                            retry={"tests/test_a.py": None, "tests/test_b.py": None})
        self.assertEqual(len(self.gh.created), 2)
        self.record(self.LATER, [{"path": "tests/test_a.py", "error": "got 0x3"}], retry={"tests/test_a.py": None})
        self.file()
        self.assertEqual((len(self.gh.created), self.gh.comments()), (3, []))

    def test_later_runs_wait_for_a_failed_create_and_survive_history_trimming(self):
        self.record(self.GREEN, [], passed=["tests/test_a.py"])
        self.record(self.RED, [{"path": "tests/test_a.py", "error": "boom"}])
        self.gh.fail = {"issue"}
        with self.assertRaises(GitHubError):
            self.file()
        self.record(self.LATER, [], passed=["tests/test_a.py"])
        for number in range(60):
            self.record(f"{number:040x}", [])
        with self.assertRaises(GitHubError):
            self.file()
        self.gh.fail = set()
        self.file()
        (number, body), = self.gh.comments()
        self.assertIn(self.RED, [run["sha"] for run in list_runs(self.database)])
        self.assertEqual((len(self.gh.created), number), (1, 41))
        self.assertTrue(body.startswith(f"fixed at {self.LATER}"))

    def test_a_comment_whose_reply_was_lost_is_not_posted_twice(self):
        self.green_then_red({"tests/test_a.py": "boom"})
        self.record(self.LATER, [{"path": "tests/test_a.py", "error": "boom"}])
        self.gh.lose_comment = True
        with self.assertRaises(GitHubError):
            self.file()
        self.file()
        self.assertEqual(len(self.gh.comments()), 1)
        self.assertEqual(unfiled_runs(self.database), [])

    def test_a_create_whose_reply_was_lost_is_finished_without_a_second_issue(self):
        self.record(self.GREEN, [], passed=["tests/test_a.py"])
        self.record(self.RED, [{"path": "tests/test_a.py", "error": "boom"}])
        self.gh.lose_create = True
        with self.assertRaises(GitHubError):
            self.file()
        self.file()
        self.assertEqual((len(self.gh.created), self.gh.comments()), (1, []))
        for name in ("AddSubIssue", "AddCard", "SetCardField"):
            self.assertIn(name, self.gh.names())
        self.assertEqual(runner_state(self.database)["tickets"], [41])

    def test_a_bug_missing_from_the_sample_is_confirmed_before_it_is_forgotten(self):
        self.green_then_red({"tests/test_a.py": "boom"})
        self.gh.states[41], self.gh.labels[41], self.reads_fail = "closed", [], True
        self.file()
        self.assertEqual(runner_state(self.database)["tickets"], [41])
        self.reads_fail = False
        self.file()
        self.assertNotIn("tickets", runner_state(self.database))

    def test_the_label_is_created_and_added_when_github_drops_it(self):
        self.gh.drop_labels = True
        self.green_then_red({"tests/test_a.py": "boom"})
        self.assertEqual(self.gh.repository_labels, {"auto-filed"})
        self.assertEqual(self.gh.labels[41], ["auto-filed"])

    def fail_then_retry(self, *names):
        self.record(self.GREEN, [], passed=["tests/test_a.py"])
        self.record(self.RED, [{"path": "tests/test_a.py", "error": "boom"}])
        self.gh.fail = set(names)
        with self.assertRaises(GitHubError):
            self.file()
        self.gh.fail = set()

    def test_a_card_added_without_a_reply_gets_its_status_on_retry(self):
        self.fail_then_retry("AddCard", "Cards")
        self.file()
        self.assertEqual((self.gh.names().count("AddCard"), self.gh.status), (1, "Todo"))

    def test_a_failed_status_write_is_retried_on_the_existing_card(self):
        self.fail_then_retry("SetCardField")
        self.file()
        self.assertEqual((self.gh.names().count("AddCard"), self.gh.status), (1, "Todo"))
        self.assertEqual(unfiled_runs(self.database), [])

    def test_a_retry_keeps_a_status_that_is_already_set(self):
        self.fail_then_retry("SetCardField")
        self.gh.status = "In Progress"
        self.file()
        self.assertEqual(self.gh.status, "In Progress")
        self.assertEqual(self.gh.names().count("SetCardField"), 1)

    def test_a_lost_create_without_its_label_is_found_by_its_marker(self):
        self.gh.drop_labels = self.gh.lose_create = True
        self.fail_then_retry()
        self.file()
        self.assertEqual((len(self.gh.created), self.gh.labels[41]), (1, ["auto-filed"]))
        self.assertIn("AddSubIssue", self.gh.names())
        self.assertIn("AddCard", self.gh.names())

    def test_a_bug_closed_behind_the_sample_gets_no_update_and_is_refiled(self):
        self.green_then_red({"tests/test_a.py": "sometimes"}, retry={"tests/test_a.py": None})
        self.rows = [{"number": 41, "state": "open", "labels": [{"name": "auto-filed"}], "body": ""}]
        self.gh.states[41] = "closed"
        self.record(self.LATER, [{"path": "tests/test_a.py", "error": "sometimes"}], retry={"tests/test_a.py": None})
        self.file()
        self.assertEqual((len(self.gh.created), self.gh.comments()), (2, []))

    def test_a_status_update_is_not_posted_on_an_unlabelled_bug(self):
        self.green_then_red({"tests/test_a.py": "boom"})
        self.rows = [{"number": 41, "state": "open", "labels": [{"name": "auto-filed"}], "body": ""}]
        self.gh.labels[41] = []
        self.record(self.LATER, [], passed=["tests/test_a.py"])
        self.file()
        self.assertEqual(self.gh.comments(), [])
        self.assertNotIn("tickets", runner_state(self.database))

    def test_a_lost_comment_is_found_behind_a_thousand_newer_ones(self):
        self.green_then_red({"tests/test_a.py": "boom"})
        self.record(self.LATER, [{"path": "tests/test_a.py", "error": "boom"}])
        self.gh.lose_comment = True
        with self.assertRaises(GitHubError):
            self.file()
        self.gh.older[41] = ["newer"] * 1100
        self.file()
        self.assertEqual(len(self.gh.comments()), 1)

    def test_a_tracked_path_with_a_space_is_filed_and_an_absent_one_is_not(self):
        self.green_then_red({"tests/test a b.py": "boom", "tests/absent.py": "boom"})
        bug, = self.gh.created
        self.assertEqual(ticket_lines(bug["body"])["Owned paths"], "`tests/test a b.py`")
        self.assertNotIn("absent", bug["body"])
        self.assertEqual(len(self.logs), 1)

    def test_an_absent_error_never_groups_with_error_text(self):
        self.green_then_red({"tests/test_a.py": "", "tests/test_b.py": "tests/test_a.py"})
        self.assertEqual(len(self.gh.created), 2)

    def test_a_card_found_right_after_a_lost_add_keeps_its_status(self):
        self.gh.status, self.gh.fail = "In Progress", {"AddCard"}
        self.green_then_red({"tests/test_a.py": "boom"})
        self.assertEqual((self.gh.status, self.gh.names().count("SetCardField")), ("In Progress", 0))
        self.assertEqual(unfiled_runs(self.database), [])

    def test_only_its_own_trailing_marker_counts_as_a_posted_comment(self):
        self.green_then_red({"tests/test_a.py": "boom"})
        marker = f"<!-- fleet-runner:{3:032x}:red:41 -->"
        self.gh.foreign[41] = [f"copied\n\n{marker}"]
        self.gh.older[41] = [f"quoting {marker} in prose"]
        self.record(self.LATER, [{"path": "tests/test_a.py", "error": "boom"}])
        self.file()
        (_, body), = self.gh.comments()
        self.assertTrue(body.endswith(marker))

    def test_a_traceback_module_with_a_space_is_owned(self):
        self.green_then_red({"tests/test_a.py": 'File "app/my core.py", line 3, in run'})
        self.assertEqual(ticket_lines(self.gh.created[0]["body"])["Owned paths"],
                         "tests/test_a.py, `app/my core.py`")

    def test_a_long_tracked_path_is_filed(self):
        self.green_then_red({self.long: "boom"})
        self.assertEqual(ticket_lines(self.gh.created[0]["body"])["Owned paths"], self.long)
