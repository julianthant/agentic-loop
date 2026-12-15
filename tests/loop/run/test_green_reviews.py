from unittest.mock import patch

from fleet.loop.run import Project
from fleet.loop.run.inputs import TrackingError
from fleet.store import open_project, seats
from fleet.tracking.api import Project as TrackedProject, Tracking

from .support import REPO
from .test_review_rounds import ReviewCase
from .test_rounds import SHA, run


class GreenReviewsTest(ReviewCase):
    def interrupted_review(self, message="tracking GET issues: timed out"):
        self.push()
        self.runs(run(conclusion="success"))
        self.check()
        self.assertEqual(self.ticket().state, "ci_green")
        fresh = self.tracking.fresh_issue

        def timeout_after_launch(repo, issue):
            if self.orcas["mac"].workers:
                raise TrackingError(message)
            return fresh(repo, issue)

        with patch.object(self.tracking, "fresh_issue", side_effect=timeout_after_launch):
            self.check()
        self.assertEqual(self.leases(), [])
        with open_project(self.project.database) as store:
            self.assertEqual(store.review_attempt(1).phase, "starting")
        [worker] = self.orcas["mac"].workers
        return worker

    def test_second_project_replaces_a_proven_exited_start_on_the_next_check(self):
        root = self.dir / "first"
        root.mkdir()
        self.loop.projects.insert(0, Project("example-org/first", root, root / "project.sqlite3",
                                             "main", self.project.hosts))
        Tracking({p.repository: TrackedProject(p.database) for p in self.loop.projects}, None,
                 accounts_database=self.accounts.path).register_projects()
        self.tracking.issues = lambda repo: self.tracking.rows if repo == REPO else []
        self.loop.machine = self.loop.machine | {"goal_first": ["codex"]}
        worker = self.interrupted_review()
        self.orcas["mac"].stop_worker(worker["dispatchId"], terminal=worker["terminal"])
        self.accounts.reservations(seats.record_exit, worker["dispatchId"], self.clock(),
                                   host="mac", terminal=worker["terminal"])
        self.clock.now += 61
        self.check()
        lease = self.reviewer()
        self.assertEqual((lease.repository, lease.commit), (REPO, SHA))
        self.assertNotEqual(lease.session.dispatch, worker["dispatchId"])
        self.check()
        self.assertEqual(len(self.reviewers()), 2)
        self.assertEqual(self.reviewer().session, lease.session)

    def test_review_backoff_keeps_the_tracking_reason_visible(self):
        worker = self.interrupted_review()
        self.accounts.reservations(seats.record_exit, worker["dispatchId"], self.clock(),
                                   host="mac", terminal="different-terminal")
        self.check()
        result = self.check()
        self.assertIn("waiting: TrackingError: tracking GET issues: timed out",
                      [a["state"] for a in result["actions"] if a["kind"] == "review" and a["issue"] == 1])
        self.clock.now += 61
        self.check()
        self.assertEqual(self.reviewer().session.dispatch, worker["dispatchId"])
        self.assertEqual(len(self.orcas["mac"].workers), 1)

    def test_review_backoff_names_the_tracking_wait_that_timed_out(self):
        message = "tracking GET issues: HTTP Error 504: issue read timed out waiting for comments (#1)"
        worker = self.interrupted_review(message)
        self.accounts.reservations(seats.record_exit, worker["dispatchId"], self.clock(),
                                   host="mac", terminal="different-terminal")
        self.check()
        result = self.check()
        self.assertIn(f"waiting: TrackingError: {message}",
                      [a["state"] for a in result["actions"] if a["kind"] == "review" and a["issue"] == 1])

    def test_open_blocker_names_the_dependency_in_the_review_action(self):
        self.push()
        self.runs(run(conclusion="success"))
        self.check()
        self.tracking.rows[0]["blocked_by"] = [{"number": 7, "state": "OPEN"}]
        result = self.check()
        self.assertIn("waiting: blocked by #7",
                      [a["state"] for a in result["actions"] if a["kind"] == "review" and a["issue"] == 1])
        self.assertEqual(self.reviewers(), [])
