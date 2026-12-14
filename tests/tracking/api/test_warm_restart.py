import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import monotonic
from unittest import TestCase
from urllib.request import urlopen

from fleet.loop.run.inputs import TIMEOUT, TrackingClient, TrackingError
from fleet.tracking.api import Project, Tracking, make_server
from fleet.tracking.poller import STALE_AFTER, Poller, Response

from .test_github import FakeGitHub

REPO = "team/project"


class HeldGitHub(FakeGitHub):
    def __init__(self):
        super().__init__()
        self.released = Event()
        self.entered = Event()

    def rest(self, path, etag, deadline=None):
        self.entered.set()
        self.released.wait(30)
        return super().rest(path, etag, deadline)

    def graphql(self, query, variables):
        self.entered.set()
        self.released.wait(30)
        return super().graphql(query, variables)


class UpdatedGitHub(FakeGitHub):
    def rest(self, path, etag, deadline=None):
        if path.endswith("/issues/7"):
            self.rest_calls.append((path, etag))
            return Response(200, {}, {"number": 7, "node_id": "issue", "body": "Updated"})
        return super().rest(path, etag, deadline)


class ChangingGitHub(FakeGitHub):
    def __init__(self, test):
        super().__init__()
        self.test = test
        self.body = "Open issue"
        self.deltas = []
        self.advance = 0
        self.comments_fail = False

    def row(self):
        return {"number": 7, "node_id": "issue", "body": self.body, "updated_at": self.body}

    def rest(self, path, etag, deadline=None):
        if "/issues?" in path:
            self.rest_calls.append((path, etag))
            if "since=" not in path:
                return Response(200, {}, [self.row()])
            rows = self.deltas.pop(0) if self.deltas else []
            return Response(500, {}, {}) if rows is None else Response(200, {}, rows)
        if "/issues/comments?" in path and self.comments_fail:
            self.rest_calls.append((path, etag))
            return Response(500, {}, {})
        return super().rest(path, None, deadline)

    def graphql(self, query, variables):
        self.test.now += self.advance
        return super().graphql(query, variables)


class WarmRestartTest(TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.snapshot = self.directory / "tracking-snapshot.json"
        self.now = 100

    def start(self, github):
        poller = Poller([{"repository": REPO, "board": 1}], github, clock=lambda: self.now)
        with redirect_stderr(StringIO()):
            tracking = Tracking({REPO: Project(self.directory / "project.sqlite3")}, poller)
        server = make_server(("127.0.0.1", 0), tracking)
        self.addCleanup(server.server_close)
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        return poller, f"http://127.0.0.1:{server.server_port}"

    def warm(self):
        poller, _ = self.start(FakeGitHub())
        poller.poll(REPO)
        self.assertTrue(self.snapshot.is_file())
        self.now = 400

    def get(self, url, path):
        began = monotonic()
        with urlopen(url + path, timeout=5) as reply:
            body = json.load(reply)
        return body, monotonic() - began

    def test_restart_answers_reads_from_the_snapshot_with_its_age_and_no_github_calls(self):
        self.warm()
        github = FakeGitHub()
        _, url = self.start(github)
        issue, elapsed = self.get(url, f"/api/issues?repo={REPO}&number=7")
        self.assertLess(elapsed, 2)
        self.assertEqual(issue["data"]["body"], "Open issue")
        self.assertEqual(issue["data"]["comments"][0]["body"], "A comment")
        self.assertEqual((issue["age_seconds"], issue["stale"], issue["restored"]), (300, True, True))
        listed, elapsed = self.get(url, f"/api/issues?repo={REPO}")
        self.assertLess(elapsed, 2)
        self.assertEqual([row["number"] for row in listed["data"]], [7])
        self.assertEqual((listed["age_seconds"], listed["stale"], listed["restored"]), (300, True, True))
        leases, elapsed = self.get(url, f"/api/leases?repo={REPO}&number=7")
        self.assertLess(elapsed, 2)
        self.assertEqual(leases, [])
        projects, elapsed = self.get(url, "/api/projects")
        self.assertLess(elapsed, 2)
        self.assertEqual(projects[0]["repository"], REPO)
        self.assertEqual((github.rest_calls, github.graph_calls), ([], []))

    def test_fresh_reads_still_refuse_restored_data(self):
        self.warm()
        github = UpdatedGitHub()
        _, url = self.start(github)
        issue, _ = self.get(url, f"/api/issues?repo={REPO}&number=7&fresh=1")
        self.assertEqual(issue["data"]["body"], "Updated")
        self.assertEqual((issue["age_seconds"], issue["stale"]), (0, False))
        self.assertNotIn("restored", issue)
        self.assertTrue(github.rest_calls)

    def test_first_cycle_reads_comments_from_the_persisted_cursor(self):
        self.warm()
        github = FakeGitHub()
        poller, _ = self.start(github)
        poller.poll(REPO)
        comment_reads = [path for path, _ in github.rest_calls if "/issues/comments?" in path]
        self.assertTrue(comment_reads)
        self.assertTrue(all("since=" in path for path in comment_reads), comment_reads)
        issues = poller.snapshot(REPO)["issues"]
        self.assertEqual((issues["age_seconds"], issues["stale"]), (0, False))
        self.assertNotIn("restored", issues)

    def test_cold_start_reads_full_comment_history(self):
        github = FakeGitHub()
        poller, _ = self.start(github)
        poller.poll(REPO)
        comment_reads = [path for path, _ in github.rest_calls if "/issues/comments?" in path]
        self.assertTrue(comment_reads)
        self.assertFalse(any("since=" in path for path in comment_reads), comment_reads)

    def test_unusable_snapshot_cold_starts_with_one_named_line(self):
        self.warm()
        saved = json.loads(self.snapshot.read_text())

        def row_case(source, change):
            sample = saved["samples"][source]
            [[number, row]] = sample["data"]["__pairs__"]
            changed = sample | {"data": {"__pairs__": [[number, row | change]]}}
            return json.dumps(saved | {"samples": saved["samples"] | {source: changed}})

        def details_case(change):
            return row_case("issue_details", change)

        def source_case(source, data):
            changed = saved["samples"][source] | {"data": data}
            return json.dumps(saved | {"samples": saved["samples"] | {source: changed}})

        cases = {
            "missing": None,
            "corrupt": '{"version": 1, "samples": {',
            "version": json.dumps(saved | {"version": saved["version"] + 1}),
            "repository": json.dumps(saved | {"repository": "team/other"}),
            "partial": json.dumps(saved | {"samples": {"issues": {"data": 7}}}),
            "dictionary key": json.dumps(saved | {"samples": saved["samples"] | {"issues": saved["samples"]["issues"]
                                                                                 | {"data": {"__pairs__": [[{"a": 1}, {}]]}}}}),
            "cursor without since": json.dumps(saved | {"feeds": saved["feeds"] | {"comments": {"full_at": 1}}}),
            "null cards": details_case({"cards": None}),
            "pull without repository": details_case({"pull_requests": [{"number": 19, "state": "OPEN"}]}),
            "card without id": details_case({"cards": [{"isArchived": False}]}),
            "null label": row_case("issues", {"labels": [None]}),
            "null pull": source_case("pulls", {"__pairs__": [[19, None]]}),
            "text head": source_case("heads", {"main": 7}),
            "text poll start": details_case({"detail_poll_start": "soon"}),
            "comment without body": json.dumps(saved | {"comments": saved["comments"] | {
                "data": {"__pairs__": [[7, [{"id": 12, "body": None}]]]}}}),
        }
        for name, text in cases.items():
            with self.subTest(name=name):
                if text is None:
                    self.snapshot.unlink(missing_ok=True)
                else:
                    self.snapshot.write_text(text)
                poller = Poller([{"repository": REPO, "board": 1}], FakeGitHub(), clock=lambda: self.now)
                lines = []
                poller.keep_snapshots({REPO: self.snapshot}, log=lines.append)
                self.assertEqual(len(lines), 1, lines)
                self.assertIn(str(self.snapshot), lines[0])
                self.assertIn("cold start", lines[0])
                sources = poller.snapshot(REPO)
                self.assertTrue(all(sample["data"] is None for sample in sources.values()), sources)
                self.assertEqual(poller.cached_comments(REPO, 7), [])

    def test_snapshot_is_written_atomically_without_credentials(self):
        self.warm()
        saved = json.loads(self.snapshot.read_text())
        self.assertEqual(saved["repository"], REPO)
        self.assertIsInstance(saved["version"], int)
        self.assertEqual([path.name for path in self.directory.iterdir() if "snapshot" in path.name],
                         ["tracking-snapshot.json"])
        self.assertNotIn("token", self.snapshot.read_text().casefold())
        self.assertEqual(self.snapshot.stat().st_mode & 0o077, 0)

    def test_restored_ages_stay_truthful_until_the_poll_confirms(self):
        self.warm()
        poller, _ = self.start(FakeGitHub())
        self.now += STALE_AFTER
        sources = poller.snapshot(REPO)
        for name in ("issues", "issue_details", "pulls"):
            with self.subTest(name=name):
                self.assertEqual(sources[name]["last_good_at"], 100)
                self.assertEqual(sources[name]["age_seconds"], 300 + STALE_AFTER)
                self.assertTrue(sources[name]["stale"])
                self.assertTrue(sources[name]["restored"])

    def test_loop_check_during_the_first_cycle_makes_no_timed_out_call(self):
        self.warm()
        github = HeldGitHub()
        self.addCleanup(github.released.set)
        poller, url = self.start(github)
        cycle = Thread(target=poller.poll, args=(REPO,))
        cycle.start()
        self.addCleanup(cycle.join)
        self.assertTrue(github.entered.wait(5))
        client = TrackingClient(url)

        def command_read(_):
            return self.get(url, f"/api/issues?repo={REPO}&number=7")[0]["data"]["number"]

        def loop_call(call):
            began = monotonic()
            try:
                call()
            except TrackingError as error:
                return str(error), monotonic() - began
            return None, monotonic() - began

        with ThreadPoolExecutor(max_workers=12) as pool:
            commands = list(pool.map(command_read, range(12)))
        results = [loop_call(call) for call in (lambda: client.project_board(REPO), lambda: client.issues(REPO),
                                                lambda: client.issue(REPO, 7))]
        self.assertEqual(commands, [7] * 12)
        for error, elapsed in results:
            self.assertLess(elapsed, TIMEOUT)
            self.assertNotIn("timed out", error or "")
        self.assertEqual(results[0][0], None)
        self.assertIn("no fresh issues", results[1][0])
        github.released.set()

    def test_restored_comments_older_than_the_issue_keep_the_issue_read_stale(self):
        github = ChangingGitHub(self)
        poller, _ = self.start(github)
        poller.poll(REPO)
        self.now, github.comments_fail = 200, True
        poller.poll(REPO)
        self.now = 205
        github = FakeGitHub()
        _, url = self.start(github)
        issue, _ = self.get(url, f"/api/issues?repo={REPO}&number=7")
        self.assertEqual(issue["data"]["comments"][0]["body"], "A comment")
        self.assertEqual((issue["last_good_at"], issue["age_seconds"], issue["stale"]), (100, 105, True))
        with self.assertRaisesRegex(TrackingError, "no fresh issues"):
            TrackingClient(url).issue(REPO, 7)
        self.assertEqual((github.rest_calls, github.graph_calls), ([], []))

    def test_live_issue_with_restored_comments_reports_the_comment_age(self):
        self.warm()
        poller, url = self.start(UpdatedGitHub())
        poller.invalidate_card(REPO, 7)
        issue, _ = self.get(url, f"/api/issues?repo={REPO}&number=7")
        self.assertEqual(issue["data"]["body"], "Updated")
        self.assertEqual(issue["data"]["comments"][0]["body"], "A comment")
        self.assertEqual((issue["age_seconds"], issue["stale"]), (300, True))

    def test_failed_second_issue_read_does_not_save_a_cursor_past_its_data(self):
        github = ChangingGitHub(self)
        poller, _ = self.start(github)
        poller.poll(REPO)
        self.now = 200
        github.body, github.advance = "Changed", 10
        github.deltas = [[github.row()], None]
        poller.poll(REPO)
        self.assertEqual(poller.snapshot(REPO)["issues"]["data"][7]["body"], "Open issue")
        self.now += 10
        github = ChangingGitHub(self)
        github.body = "Changed"
        poller, _ = self.start(github)
        poller.poll(REPO)
        self.assertEqual(poller.snapshot(REPO)["issues"]["data"][7]["body"], "Changed")

    def test_overdue_reconciliation_waits_for_the_cycle_after_a_warm_one(self):
        self.warm()
        self.now = 100 + 3600 + 5
        github = FakeGitHub()
        poller, _ = self.start(github)
        poller.poll(REPO)
        first = [path for path, _ in github.rest_calls if "/issues/comments?" in path]
        self.assertTrue(first)
        self.assertTrue(all("since=" in path for path in first), first)
        github.rest_calls.clear()
        self.now += 12
        poller.poll(REPO)
        second = [path for path, _ in github.rest_calls if "/issues/comments?" in path]
        self.assertTrue(any("since=" not in path for path in second), second)

    def test_restart_drops_saved_card_revisions_so_new_writes_stay_visible(self):
        def tracking_with_writer():
            poller = Poller([{"repository": REPO, "board": 1}], FakeGitHub(), clock=lambda: self.now)
            with redirect_stderr(StringIO()):
                tracking = Tracking({REPO: Project(self.directory / "project.sqlite3")}, poller,
                                    card_writer=lambda card_id, field, value: value)
            return poller, tracking

        poller, tracking = tracking_with_writer()
        poller.poll(REPO)
        tracking.write_card(REPO, 7, "stage", "Coding")
        self.now = 200
        poller.poll(REPO)
        self.assertGreaterEqual(poller.snapshot(REPO)["issue_details"]["data"][7]["card_revision"], 1)
        self.assertIn("card_revision", self.snapshot.read_text())
        self.now = 210
        poller, tracking = tracking_with_writer()
        tracking.write_card(REPO, 7, "stage", "Reviewing")
        [listed] = tracking.read("issues", REPO, None)["data"]
        self.assertEqual(listed["card"]["stage"], {"name": "Reviewing"})

    def test_failed_detail_batch_after_a_restart_keeps_the_saved_checkpoint(self):
        class FailingDetails(FakeGitHub):
            def graphql(self, query, variables):
                if "query IssueDetails" in query:
                    self.graph_calls.append(variables)
                    return Response(503, {}, {})
                return super().graphql(query, variables)

        self.warm()
        poller, _ = self.start(FailingDetails())
        poller.poll(REPO)
        self.assertTrue(poller.snapshot(REPO)["issue_details"]["error"])
        self.now = 500
        github = FakeGitHub()
        _, url = self.start(github)
        issue, _ = self.get(url, f"/api/issues?repo={REPO}&number=7")
        self.assertEqual((issue["last_good_at"], issue["age_seconds"]), (100, 400))
        self.assertEqual(issue["data"]["card"]["id"], "card")
        leases, _ = self.get(url, f"/api/leases?repo={REPO}&number=7")
        self.assertEqual(leases, [])
        self.assertEqual((github.rest_calls, github.graph_calls), ([], []))
