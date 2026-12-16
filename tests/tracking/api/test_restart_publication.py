from contextlib import contextmanager
from threading import Event, Thread

from fleet.tracking.poller import STALE_AFTER

from .test_warm_restart import REPO, LaterGitHub, WarmRestartCase


class HeldDetails(LaterGitHub):
    def __init__(self):
        super().__init__("New ruling")
        self.entered = Event()
        self.release = Event()

    def graphql(self, query, variables):
        if "query IssueDetails" in query:
            self.entered.set()
            self.release.wait(30)
        return super().graphql(query, variables)


class RestartPublicationTest(WarmRestartCase):
    def test_slow_details_keep_the_newer_discussion_even_when_stale(self):
        self.warm()
        github = HeldDetails()
        poller, url = self.start(github)
        cycle = Thread(target=poller.poll, args=(REPO,))
        cycle.start()
        self.addCleanup(cycle.join)
        self.addCleanup(github.release.set)
        self.assertTrue(github.entered.wait(5))
        self.now += STALE_AFTER + 1
        before = github.rest_calls.copy(), github.graph_calls.copy()
        sources, _, _ = poller.issue_snapshot(REPO, 7)
        discussion = sources["comments"]
        self.assertNotIn("restored", discussion)
        self.assertEqual((discussion["age_seconds"], discussion["stale"]), (STALE_AFTER + 1, True))
        issue, elapsed = self.get(url, f"/api/issues?repo={REPO}&number=7")
        self.assertLess(elapsed, 2)
        self.assertEqual([row["body"] for row in issue["data"]["comments"]], ["New ruling"])
        self.assertEqual((issue["age_seconds"], issue["stale"], issue["restored"]), (self.now - 100, True, True))
        self.assertEqual((github.rest_calls, github.graph_calls), before)

    def test_publication_on_unlock_preserves_the_captured_answers(self):
        self.warm()
        checkpoint = self.snapshot.read_bytes()
        for view in ("list", "numbered", "status"):
            with self.subTest(view=view):
                self.snapshot.write_bytes(checkpoint)
                poller, _ = self.start(LaterGitHub("New ruling"))
                project = poller._projects[REPO]
                lock = project.state_lock

                @contextmanager
                def publish_on_unlock():
                    with lock:
                        yield
                    project.state_lock = lock
                    poller.poll(REPO)

                project.state_lock = publish_on_unlock()
                if view == "numbered":
                    sources, _, _ = poller.issue_snapshot(REPO, 7)
                    self.assertTrue(sources["comments"]["restored"])
                    self.assertEqual(sources["comments"]["data"][0]["body"], "A comment")
                elif view == "list":
                    sources, comments = poller.list_snapshot(REPO)
                    self.assertEqual(comments(7)[0]["body"], "A comment")
                    self.assertEqual(sources["issues"]["data"][7]["body"], "Open issue")
                    self.assertEqual(sources["issue_details"]["data"][7]["cards"][0]["id"], "card")
                else:
                    sources = poller.sources(REPO)
                for name in ("issues", "issue_details"):
                    self.assertTrue(sources[name]["restored"])
                    self.assertEqual(sources[name]["age_seconds"], 300)
                self.assertEqual(poller.cached_comments(REPO, 7)[0]["body"], "New ruling")
                self.assertNotIn("restored", poller.snapshot(REPO)["issues"])
