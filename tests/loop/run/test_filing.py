import json
import re
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from fleet.github.client import GitHub, GitHubError
from fleet.github.tickets import ticket_lines
from fleet.loop.run import Project
from fleet.loop.run.filing import file_bugs
from fleet.store.runs import record_page, record_report, reserve_run, runner_state, unfiled_runs
from tests.github.fake import FakeGh

REPO = "example-org/example-app"
GREEN, RED, LATER = "a" * 40, "b" * 40, "c" * 40
MERGE = "d" * 40
CONFIG = {"full_suite": {"command": ["run"], "milestone": "First cut", "parent": "#9"},
          "hosts": {"wsl": {"checkout": "app"}}}


class Board(FakeGh):
    def __init__(self):
        super().__init__()
        self.created = []

    def __call__(self, args, payload):
        reply = super().__call__(args, payload)
        if args[1] != "graphql" and args[3] == f"repos/{REPO}/issues" and not reply.returncode:
            number = 41 + len(self.created)
            self.created.append(json.loads(payload) | {"number": number})
            return self.reply(0, {"number": number, "node_id": f"I{number}",
                                  "html_url": f"https://example.test/{number}"})
        return reply

    def graphql(self, name, variables):
        if name == "CardField":
            self.status = None
        return super().graphql(name, variables)

    def comments(self):
        return [(int(match[1]), body["body"]) for name, body in self.calls
                if (match := re.search(r"/issues/(\d+)/comments$", name))]


class FilingTest(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        for name in ("tests/test_a.py", "tests/test_b.py", "tests/test_c.py", "app/core.py"):
            (self.root / name).parent.mkdir(exist_ok=True)
            (self.root / name).write_text("")
        self.database = self.root / "project.sqlite3"
        self.project = Project(REPO, self.root, self.database, "main", {})
        self.rows, self.logs, self.count = [], [], 0
        tracking = SimpleNamespace(
            issues=lambda repo: self.rows, project_board=lambda repo: 5,
            milestones=lambda repo: {"2": {"number": 2, "title": "First cut", "state": "open"}})
        self.loop = SimpleNamespace(tracking=tracking, log=self.logs.append)
        self.gh = Board()
        self.enterContext(patch("fleet.loop.run.filing.GitHub", lambda: GitHub(self.gh)))

    def record(self, sha, red, passed=(), retry=None, merges=(MERGE,)):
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
                      "merges": {GREEN: list(merges)}}
            self.send(run | {"outcome": "fail" if failed else "pass"}, report, True)

    def send(self, run, report, confirmation):
        record_page(self.database, run["id"], 1, json.dumps(report).encode(), confirmation=confirmation)
        return record_report(self.database, run, pages=1, confirm_deadline=None if confirmation else 100,
                             confirmation=confirmation)[0]

    def file(self, config=CONFIG):
        file_bugs(self.loop, self.project, config)

    def green_then_red(self, red, **options):
        self.record(GREEN, [], passed=["tests/test_a.py", "tests/test_b.py", "tests/test_c.py"])
        self.record(RED, [{"path": path, "error": error} for path, error in red.items()], **options)
        self.file()

    def test_a_confirmed_red_file_becomes_a_complete_bug(self):
        self.green_then_red({"tests/test_a.py": 'File "app/core.py", line 3: boom'})
        bug, = self.gh.created
        self.assertEqual((bug["type"], bug["labels"], bug["milestone"]), ("Bug", ["auto-filed"], 2))
        lines = ticket_lines(bug["body"])
        self.assertEqual(lines["Owned paths"], "tests/test_a.py, app/core.py")
        self.assertEqual(lines["Stop when"], "`tests/test_a.py` is green on a later full-suite run.")
        self.assertEqual((lines["Tier"], lines["Parent"]), ("normal", "#9"))
        for text in (MERGE, GREEN, RED, "boom", f"fleet runner log --sha {RED} --repo {REPO}", "Runner key: "):
            self.assertIn(text, bug["body"])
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
        self.record(LATER, [{"path": "tests/test_a.py", "error": "sometimes"}], retry={"tests/test_a.py": None})
        self.file()
        self.assertEqual(len(self.gh.created), 1)
        (number, body), = self.gh.comments()
        self.assertEqual(number, 41)
        self.assertIn(LATER, body)

    def test_a_closed_ticket_with_the_same_key_files_a_new_bug(self):
        self.green_then_red({"tests/test_a.py": "sometimes"}, retry={"tests/test_a.py": None})
        self.rows = [{"number": 41, "state": "closed", "labels": [{"name": "auto-filed"}],
                      "body": self.gh.created[0]["body"]}]
        self.file()
        self.assertNotIn("tickets", runner_state(self.database))
        self.record(LATER, [{"path": "tests/test_a.py", "error": "sometimes"}], retry={"tests/test_a.py": None})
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
        self.record(LATER, [{"path": "tests/test_a.py", "error": "changed"}])
        self.file()
        self.file()
        self.record(MERGE, [], passed=["tests/test_a.py"])
        self.file()
        still, fixed = self.gh.comments()
        self.assertEqual((still[0], fixed[0]), (41, 41))
        self.assertIn("Still red", still[1])
        self.assertIn(LATER, still[1])
        self.assertTrue(fixed[1].startswith(f"fixed at {MERGE}"))
        self.assertEqual(len(self.gh.created), 1)
        self.assertNotIn("PATCH", " ".join(self.gh.names()))

    def test_a_refused_body_files_nothing_and_is_logged(self):
        self.record(GREEN, [], passed=["tests/test_a.py"])
        self.record(RED, [{"path": "tests/test_a.py", "error": "boom"}])
        self.file({"full_suite": {"command": ["run"]}, "hosts": CONFIG["hosts"]})
        self.assertEqual(self.gh.calls, [])
        line, = self.logs
        self.assertIn("'Milestone:' is empty", line)
        self.assertEqual(unfiled_runs(self.database), [])

    def test_a_failed_write_is_retried_without_a_second_issue(self):
        self.record(GREEN, [], passed=["tests/test_a.py"])
        self.record(RED, [{"path": "tests/test_a.py", "error": "boom"}])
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

    def test_local_paths_and_ticket_lines_in_an_error_stay_out_of_the_ticket(self):
        home = "/".join(("", "home", "someone"))
        self.green_then_red({"tests/test_a.py": f"{home}/app/app/core.py failed\nTier: top\nOwned paths: **"})
        bug, = self.gh.created
        self.assertNotIn("someone", bug["body"])
        lines = ticket_lines(bug["body"])
        self.assertEqual((lines["Tier"], lines["Owned paths"]), ("normal", "tests/test_a.py, app/core.py"))
