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

from fleet.loop.decide import HOLD_LABEL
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


class CommentFailureGitHub(FakeGitHub):
    def __init__(self):
        super().__init__()
        self.comments_fail = False

    def rest(self, path, etag, deadline=None):
        if "/issues/comments?" in path and self.comments_fail:
            self.rest_calls.append((path, etag))
            return Response(500, {}, {})
        return super().rest(path, None, deadline)


class FailingDetails(FakeGitHub):
    def graphql(self, query, variables):
        if "query IssueDetails" in query:
            self.graph_calls.append(variables)
            return Response(503, {}, {})
        return super().graphql(query, variables)


class LaterGitHub(CommentFailureGitHub):
    def __init__(self, comment="A comment"):
        super().__init__()
        self.comment = comment

    def rest(self, path, etag, deadline=None):
        if "/issues?" in path:
            self.rest_calls.append((path, etag))
            return Response(200, {}, [{"number": 7, "node_id": "issue", "body": "Open issue",
                                       "labels": [{"name": HOLD_LABEL}]}])
        if "/issues/comments?" in path and not self.comments_fail:
            self.rest_calls.append((path, etag))
            return Response(200, {}, [{"id": 12, "body": self.comment,
                                       "issue_url": "https://api.github.com/repos/team/project/issues/7"}])
        if "/issues/7/comments?" in path:
            self.rest_calls.append((path, etag))
            return Response(200, {}, [{"id": 12, "body": self.comment}])
        return super().rest(path, etag, deadline)


class WarmRestartCase(TestCase):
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


class WarmRestartTest(WarmRestartCase):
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

    def test_poller_starts_cold_and_replaces_restored_answers(self):
        self.warm()
        github = FakeGitHub()
        poller, _ = self.start(github)
        poller.poll(REPO)
        comment_reads = [path for path, _ in github.rest_calls if "/issues/comments?" in path]
        self.assertTrue(comment_reads)
        self.assertFalse(any("since=" in path for path in comment_reads), comment_reads)
        sources = poller.snapshot(REPO)
        for name in ("issues", "issue_details"):
            with self.subTest(name=name):
                self.assertEqual((sources[name]["age_seconds"], sources[name]["stale"]), (0, False))
                self.assertNotIn("restored", sources[name])

    def test_unusable_snapshot_cold_starts_with_one_named_line(self):
        self.warm()
        saved = json.loads(self.snapshot.read_text())

        def changed(change):
            copy = json.loads(json.dumps(saved))
            change(copy)
            return json.dumps(copy)

        def detail(field, value):
            return changed(lambda copy: copy["issue_details"]["data"][0][1].__setitem__(field, value))

        def issue(field, value):
            return changed(lambda copy: copy["issues"]["data"][0].__setitem__(field, value))

        def comment(field, value):
            return changed(lambda copy: copy["comments"]["data"][0][1][0].__setitem__(field, value))

        link = {"number": 8, "state": "open", "repository": {"nameWithOwner": REPO}}
        cases = {
            **{f"missing {key}": changed(lambda copy: copy["issue_details"]["data"][0][1].pop(key))
               for key in ("parent", "sub_issues", "blocked_by")},
            "lowercase blocker": detail("blocked_by", [link]),
            "merged parent": detail("parent", link | {"state": "MERGED"}),
            "invalid sub-issue": detail("sub_issues", [link | {"state": "UNKNOWN"}]),
            "lowercase pull": detail("pull_requests", [link]),
            "missing": None,
            "corrupt": '{"version": 2, "issues": {',
            "version": json.dumps(saved | {"version": saved["version"] + 1}),
            "repository": json.dumps(saved | {"repository": "team/other"}),
            "partial": changed(lambda copy: copy.pop("comments")),
            "cursor": json.dumps(saved | {"feeds": {"comments": {"full_at": 1}}}),
            "object issue number": issue("number", {"a": 1}),
            "text detail number": changed(lambda copy: copy["issue_details"]["data"][0].__setitem__(0, "7")),
            "detail for an unlisted issue": changed(lambda copy: copy["issue_details"]["data"][0].__setitem__(0, 8)),
            "repeated issue": changed(lambda copy: copy["issues"]["data"].append(copy["issues"]["data"][0])),
            "text fetch time": changed(lambda copy: copy["issues"].__setitem__("last_good_at", "100")),
            "null label": issue("labels", [None]),
            "null body type": issue("body", 7),
            "null cards": detail("cards", None),
            "card without id": detail("cards", [{"isArchived": False}]),
            "null card stage": detail("cards", [{"id": "card", "stage": {"name": None}}]),
            "null pull link": detail("pull_requests", [None]),
            "pull without repository": detail("pull_requests", [{"number": 19, "state": "OPEN"}]),
            "text poll start": detail("detail_poll_start", "soon"),
            "saved card revision": detail("card_revision", 1),
            "comment without body": comment("body", None),
            "text comment id": comment("id", "12"),
            "unrepresentable fetch time": changed(lambda copy: copy["issues"].__setitem__("last_good_at", 10 ** 400)),
            "issues without details": changed(lambda copy: copy["issue_details"].__setitem__("data", [])),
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
                self.assertFalse(any("restored" in sample for sample in sources.values()), sources)
                self.assertEqual(poller.cached_comments(REPO, 7), [])

    def test_snapshot_is_written_atomically_without_credentials(self):
        self.warm()
        saved = json.loads(self.snapshot.read_text())
        self.assertEqual(saved["repository"], REPO)
        self.assertIsInstance(saved["version"], int)
        self.assertEqual([path.name for path in self.directory.iterdir() if "snapshot" in path.name],
                         ["tracking-snapshot.json"])
        text = self.snapshot.read_text()
        for word in ("token", "card_revision", "detail_poll_start", "since", "full_at"):
            self.assertNotIn(word, text.casefold())
        self.assertEqual(set(saved), {"version", "repository", "issues", "issue_details", "comments"})
        self.assertEqual(self.snapshot.stat().st_mode & 0o077, 0)

    def test_restored_ages_stay_truthful_until_the_poll_confirms(self):
        self.warm()
        poller, _ = self.start(FakeGitHub())
        self.now += STALE_AFTER
        sources = poller.snapshot(REPO)
        for name in ("issues", "issue_details"):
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
        github = CommentFailureGitHub()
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

    def test_card_writes_after_a_restart_stay_visible_before_the_first_poll(self):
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
        self.assertNotIn("card_revision", self.snapshot.read_text())
        self.now = 210
        poller, tracking = tracking_with_writer()
        tracking.write_card(REPO, 7, "stage", "Reviewing")
        [listed] = tracking.read("issues", REPO, None)["data"]
        self.assertEqual(listed["card"]["stage"], {"name": "Reviewing"})

    def test_failed_detail_batch_after_a_restart_keeps_the_saved_checkpoint(self):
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

    def test_live_issues_with_restored_details_report_the_details_age(self):
        self.warm()
        poller, url = self.start(FailingDetails())
        poller.poll(REPO)
        issue, _ = self.get(url, f"/api/issues?repo={REPO}&number=7")
        self.assertEqual((issue["age_seconds"], issue["stale"], issue.get("restored")), (300, True, True))
        listed, _ = self.get(url, f"/api/issues?repo={REPO}")
        self.assertEqual((listed["age_seconds"], listed["stale"], listed.get("restored")), (300, True, True))
        client = TrackingClient(url)
        for call in (lambda: client.issue(REPO, 7), lambda: client.issues(REPO)):
            with self.assertRaisesRegex(TrackingError, "no fresh issues"):
                call()

    def test_list_batch_from_restored_comments_reports_their_age(self):
        poller, _ = self.start(LaterGitHub())
        poller.poll(REPO)
        self.now = 400
        github = LaterGitHub()
        github.comments_fail = True
        poller, url = self.start(github)
        poller.poll(REPO)
        listed, _ = self.get(url, f"/api/issues?repo={REPO}")
        self.assertEqual([row["number"] for row in listed["data"]], [7])
        self.assertEqual((listed["age_seconds"], listed["stale"], listed.get("restored")), (300, True, True))
        with self.assertRaisesRegex(TrackingError, "no fresh issues"):
            TrackingClient(url).issues(REPO)

    def test_confirmed_comments_retire_the_restored_answer(self):
        poller, _ = self.start(LaterGitHub())
        poller.poll(REPO)
        self.now = 400
        github = LaterGitHub("New ruling")
        poller, url = self.start(github)
        poller.poll(REPO)
        self.now = 412
        github.comments_fail = True
        poller.poll(REPO)
        self.assertNotIn("A comment", json.dumps(poller.cached_comments(REPO, 7)))
        issue, _ = self.get(url, f"/api/issues?repo={REPO}&number=7")
        self.assertEqual([row["body"] for row in issue["data"]["comments"]], ["New ruling"])
        self.assertNotIn("restored", issue)
