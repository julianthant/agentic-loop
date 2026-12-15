import json
import re
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from fleet.github.checkout import git
from fleet.github.client import GitHub, GitHubError
from fleet.loop.run import Project
from fleet.loop.run.filing import file_bugs
from fleet.loop.run.inputs import TrackingError
from fleet.store.runs import record_page, record_report, reserve_run
from tests.github.fake import FakeGh

REPO = "example-org/example-app"
CONFIG = {"full_suite": {"command": ["run"], "milestone": "First cut", "parent": "#9"},
          "hosts": {"wsl": {"checkout": "app"}}}


class Board(FakeGh):
    def __init__(self):
        super().__init__()
        self.created, self.states, self.labels, self.repository_labels = [], {}, {}, set()
        self.drop_labels = self.lose_create = self.lose_comment = self.carded = False
        self.older, self.foreign, self.close_after_read, self.unlabelled = {}, {}, set(), {}

    def __call__(self, args, payload):
        if args[1] == "graphql":
            self.carded = self.carded or "mutation AddCard" in json.loads(payload)["query"]
            return super().__call__(args, payload)
        method, path, body = args[2], args[3], json.loads(payload)
        if len(body.get("body") or "") > 65536:
            return self.reply(1, {"message": "body is too long"})
        if path.endswith("/comments"):
            if "comment" in self.fail:
                return self.reply(1, {"message": "comment refused"})
            reply = super().__call__(args, payload)
            lost, self.lose_comment = self.lose_comment, False
            return self.reply(1, {"message": "reply lost"}) if lost else reply
        self.calls.append((f"{method} {path}", body))
        if added := re.fullmatch(r"repos/[^/]+/[^/]+/issues/(\d+)/labels", path):
            if "labels" in self.fail:
                return self.reply(1, {"message": "labels refused"})
            number = int(added[1])
            self.labels[number] = sorted({*self.labels.get(number, []), *body["labels"]})
            return self.reply(0, [{"name": name} for name in self.labels[number]])
        if "/labels" in path:
            if method == "POST":
                self.repository_labels.add(body["name"])
            found = method == "POST" or path.rsplit("/", 1)[1] in self.repository_labels
            return self.reply(0, {"name": "auto-filed"}) if found else self.reply(1, {"message": "Not Found"})
        if method == "POST":
            if "issue" in self.fail:
                return self.reply(1, {"message": "Validation Failed"})
            number = 41 + len(self.created)
            self.created.append(body | {"number": number})
            self.labels[number] = [] if self.drop_labels else body["labels"]
            if self.lose_create:
                self.lose_create = False
                return self.reply(1, {"message": "reply lost"})
        else:
            if method in self.fail:
                return self.reply(1, {"message": f"{method} refused"})
            number = int(path.rsplit("/", 1)[1])
            if method == "PATCH":
                self.labels[number] = body["labels"]
        return self.reply(0, {"number": number, "node_id": f"I{number}", "html_url": f"https://example.test/{number}",
                              "labels": [{"name": name} for name in self.labels.get(number, ["auto-filed"])]})

    def remove_label(self, number):
        self.unlabelled[number], self.labels[number] = self.labels[number], []

    def graphql(self, name, variables):
        if name == "FiledIssues":
            nodes = [{"number": row["number"], "body": row["body"], "viewerDidAuthor": True,
                      "state": self.states.get(row["number"], "open").upper(),
                      "labels": {"nodes": [{"name": label} for label in self.labels[row["number"]]]},
                      "timelineItems": self.timeline(row["number"], None)}
                     for row in self.created]
            return {"repository": {"issues": {"nodes": nodes, "pageInfo": {"hasNextPage": False, "endCursor": None}}}}
        if name == "Unlabelled":
            return {"repository": {"issue": {"timelineItems": self.timeline(variables["number"], variables["before"])}}}
        if name == "Receipt":
            number = variables["number"]
            bodies = [body for issue, body in self.comments() if issue == number] + self.older.get(number, [])
            end = len(bodies) if variables["before"] is None else int(variables["before"])
            start = max(0, end - 100)
            state = self.states.get(number, "open").upper()
            if number in self.close_after_read:
                self.states[number] = "closed"
            written = next((row["body"] for row in self.created if row["number"] == number), "")
            return {"repository": {"issue": {
                "state": state, "body": written, "viewerDidAuthor": True,
                "labels": {"nodes": [{"name": label} for label in self.labels.get(number, ["auto-filed"])]},
                "comments": {"nodes": [{"body": body, "viewerDidAuthor": True} for body in bodies[start:end]]
                             + [{"body": body, "viewerDidAuthor": False} for body in self.foreign.get(number, [])],
                             "pageInfo": {"hasPreviousPage": start > 0, "startCursor": str(start)}}}}}
        if name == "Resolve" and "targeti" in variables:
            number = variables["targeti"]
            self.resumed = {"id": f"I{number}", "number": number, "url": f"https://example.test/{number}",
                            "state": "OPEN", "milestone": {"number": 2}, "parent": None,
                            "projectItems": {"nodes": [{"id": "CARD", "project": {"id": "BOARD"}}] if self.carded else []},
                            "blockedBy": {"nodes": []}}
        return super().graphql(name, variables)

    def timeline(self, number, before):
        events = self.unlabelled.get(number, [])
        end = len(events) if before is None else int(before)
        start = max(0, end - 100)
        return {"nodes": [{"label": {"name": label}} for label in events[start:end]],
                "pageInfo": {"hasPreviousPage": start > 0, "startCursor": str(start)}}

    def comments(self):
        return [(int(match[1]), body["body"]) for name, body in self.calls
                if (match := re.search(r"/issues/(\d+)/comments$", name))]


class FilingFixture(TestCase):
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
        self.milestones = {"2": {"number": 2, "title": "First cut", "state": "open"}}
        tracking = SimpleNamespace(
            issues=lambda repo: self.rows, project_board=lambda repo: 5, fresh_issue=self.fresh_issue,
            milestones=lambda repo: self.milestones)
        self.now = 0
        self.loop = SimpleNamespace(tracking=tracking, log=self.logs.append, clock=lambda: self.now)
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

    def record_unavailable(self, run):
        reserve_run(self.database, {key: run[key] for key in ("id", "sha", "started_at")} | {"deadline": 100})
        self.assertEqual(self.send(run, {"red": [], "passed": []}, False), "recorded")

    def send(self, run, report, confirmation):
        record_page(self.database, run["id"], 1, json.dumps(report).encode(), confirmation=confirmation)
        return record_report(self.database, run, pages=1, confirm_deadline=None if confirmation else 100,
                             confirmation=confirmation)[0]

    def file(self, config=CONFIG):
        file_bugs(self.loop, self.project, config)

    def green_then_red(self, red, **options):
        self.record(self.GREEN, [], passed=["tests/test_a.py", "tests/test_b.py", "tests/test_c.py"])
        self.file()
        self.record(self.RED, [{"path": path, "error": error} for path, error in red.items()], **options)
        self.file()

    def fail_then_retry(self, *names):
        self.record(self.GREEN, [], passed=["tests/test_a.py"])
        self.record(self.RED, [{"path": "tests/test_a.py", "error": "boom"}])
        self.gh.fail = set(names)
        with self.assertRaises(GitHubError):
            self.file()
        self.gh.fail = set()

    def label_writes(self):
        return [name for name, _ in self.gh.calls
                if name.startswith("PATCH") or re.fullmatch(r"POST .*/issues/\d+/labels", name)]

    def commit_files(self, paths):
        for path in paths:
            (self.root / path).parent.mkdir(parents=True, exist_ok=True)
            (self.root / path).write_text("")
        identity = ("-c", "user.name=test", "-c", "user.email=test", "-c", "commit.gpgsign=false")
        for command in (("add", *paths), (*identity, "commit", "-q", "-m", "files")):
            self.assertEqual(git(self.root, *command)[0], 0)
        return git(self.root, "rev-parse", "HEAD")[1]
