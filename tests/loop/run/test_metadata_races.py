import os
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from threading import Event
from unittest.mock import patch

from fleet.cli.track import TrackingError, api
from fleet.github.client import GitHubError
from fleet.loop.run.advisor import advisor_lock
from fleet.loop.run.custody import replacement_lock
from fleet.store import open_project

from .support import REPO, row
from .test_metadata_recheck import check, landing
from .test_metadata_round import CorrectionCase
from .test_rounds import BRANCH


class MetadataRaceTest(CorrectionCase):
    def assert_edit_preserved(self, owner):
        before = self.pr.copy()
        writes = list(self.patches())
        code, output = self.invoke("--prepare-metadata", owner=owner)
        self.assertEqual(code, 1, output)
        self.assertIn("changed", output)
        self.assertEqual((self.pr, self.patches(), self.owner()), (before, writes, owner))

    def test_preparation_preserves_another_authors_body_or_title(self):
        _, owner = self.failed_metadata()
        self.body.write_text("Title: Task\n\nCorrection.")
        original = self.pr.copy()
        for edit in ({"body": "Operator body"}, {"title": "Operator title"}):
            with self.subTest(edit=edit):
                self.pr = original | edit
                self.assert_edit_preserved(owner)
        self.assertEqual(self.patches(), [])

    def test_retry_after_uncertain_write_preserves_an_unrelated_edit(self):
        _, owner = self.failed_metadata()
        self.body.write_text("Title: Task\n\nCorrection.")

        def read(query, variables):
            if self.patches():
                raise GitHubError("readback unavailable")
            return self.github_query(query, variables)

        with patch("fleet.github.client.GitHub.graphql", side_effect=read):
            self.assertEqual(self.invoke("--prepare-metadata", owner=owner)[0], 1)
        corrected = self.pr.copy()
        self.edit("Operator body")
        self.assert_edit_preserved(owner)
        self.pr = corrected | {"title": "Operator title"}
        self.assert_edit_preserved(owner)
        self.pr = corrected
        self.prepare(owner)
        self.assertEqual(len(self.patches()), 1)

    def resume(self, owner):
        before = self.ticket()
        code, output = self.invoke("--blocked", "Waiting on: issue:2", owner=owner)
        self.assertEqual(code, 0, output)
        self.tracking.rows.append(row(2, status="In Progress") | {"state": "closed"})
        self.polls(4)
        resumed = self.ticket()
        self.assertEqual((resumed.source, resumed.head_sha, resumed.failure, resumed.notes),
                         ("landing", before.head_sha, before.failure, before.notes))
        self.assertIn("--prepare-metadata", self.coders()[-1]["brief"])
        self.assertIn(before.notes, self.coders()[-1]["brief"])
        return self.owner()

    def test_dependency_resume_still_requires_preparation(self):
        _, owner = self.failed_metadata()
        resumed = self.resume(owner)
        code, output = self.invoke("--pushed", self.empty_commit(), owner=resumed)
        self.assertEqual(code, 1, output)
        self.assertIn("--prepare-metadata", output)

    def test_dependency_resume_keeps_confirmed_preparation(self):
        _, owner = self.failed_metadata()
        self.body.write_text("Title: Task\n\nCorrection.")
        self.prepare(owner)
        resumed = self.resume(owner)
        head = self.empty_commit()
        self.push(head, owner=resumed)
        self.assertEqual((len(self.patches()), self.ticket().state), (1, "landing_check"))

    def test_release_target_cannot_prepare_while_its_lease_still_exists(self):
        _, owner = self.failed_metadata()
        self.body.write_text("Title: Task\n\nCorrection.")
        [coder] = self.leases()
        with open_project(self.project.database) as store:
            store.begin_release(1, "release", "requeue", [{"role": "coder", "session": asdict(coder.session)}], None)
        code, output = self.invoke("--prepare-metadata", owner=owner)
        self.assertEqual(code, 1, output)
        self.assertIn("being released", output)
        self.assertEqual((self.owner(), self.patches()), (owner, []))

    def test_releasing_stage_refuses_publication_and_repeated_confirmation(self):
        _, owner = self.failed_metadata()
        self.body.write_text("Title: Task\n\nCorrection.")
        with open_project(self.project.database) as store:
            store.set_stage(1, "coder", "Releasing", None)
            self.assertEqual(self.invoke("--prepare-metadata", owner=owner)[0], 1)
            self.assertEqual(self.patches(), [])
            store.set_stage(1, "coder", "Coding", None)
            self.prepare(owner)
            store.set_stage(1, "coder", "Releasing", None)
            self.assertEqual(self.invoke("--prepare-metadata", owner=owner)[0], 1)
        self.assertEqual(len(self.patches()), 1)

    def test_delayed_write_allows_another_lease_to_renew_and_serializes_preparations(self):
        _, (dispatch, terminal) = self.failed_metadata()
        [coder] = self.leases()
        self.open_lease(issue=2, age=60)
        other = next(lease for lease in self.leases() if lease.issue == 2)
        prepare = {"action": "done", "role": "coder", "branch": BRANCH, "worktree": str(self.worktree),
                   "dispatch": dispatch, "terminal": terminal, "prepare_metadata": "Title: Task\n\nCorrection."}
        update = {"action": "update", "role": "coder", "dispatch": other.session.dispatch,
                  "terminal": other.session.terminal}
        entered, release = Event(), Event()

        def slow_write(*args):
            entered.set()
            if not release.wait(5):
                raise RuntimeError("lease renewal stalled")
            return self.github_rest(*args)

        with (patch.dict(os.environ, {"FLEET_API_URL": self.url}),
              patch("fleet.github.client.GitHub.rest", side_effect=slow_write), ThreadPoolExecutor(2) as pool):
            first = pool.submit(api, "leases", prepare, repo=REPO, number=1)
            try:
                self.assertTrue(entered.wait(5))
                second = pool.submit(api, "leases", prepare, repo=REPO, number=1)
                renewed = api("leases", update, repo=REPO, number=2, timeout=2)
                self.assertEqual(renewed["issue"], 2)
                for mutation in ({"action": "delete"}, {"action": "replace",
                                   "session": asdict(coder.session) | {"dispatch": "replacement"}}):
                    with self.assertRaisesRegex(TrackingError, "metadata preparation"):
                        api("leases", mutation | {"role": "coder", "dispatch": dispatch, "terminal": terminal},
                            repo=REPO, number=1, timeout=2)
                for lock in (advisor_lock(REPO, 1, blocking=False),
                             replacement_lock(self.project.database, 1, "coder", blocking=False)):
                    with self.assertRaises(BlockingIOError), lock:
                        self.fail("publication did not exclude a same-ticket release or replacement")
            finally:
                release.set()
            self.assertEqual(first.result(), {"prepared": True})
            self.assertEqual(second.result(), {"prepared": True})
        self.assertEqual(len(self.patches()), 1)
        with patch.dict(os.environ, {"FLEET_API_URL": self.url}):
            api("leases", {"action": "delete", "role": "coder", "dispatch": dispatch, "terminal": terminal},
                repo=REPO, number=1)
        self.assertEqual([lease.issue for lease in self.leases()], [2])

    def change_during_logs(self, change):
        self.approve()
        head = self.remote_sha()
        self.runs(landing(head, number=101), landing(head, path=".github/workflows/pr.yml"))
        self.required = [check()]
        reads = []

        def errors(repo, sha, cursor):
            reads.append(sha)
            change(head)
            return {"jobs": [{"run_id": 102, "name": "PR metadata", "errors": ["old failure"]}]}

        self.tracking.ci_errors = errors
        self.check()
        self.assertEqual(reads, [head])
        self.assertEqual((self.ticket().state, self.ticket().ci_rounds, self.coders()), ("landing", 0, []))
        return head

    def test_metadata_pass_during_log_fetch_does_not_spend_a_retry(self):
        def passed(head):
            self.required = [check(bucket="pass", run=103)]
            self.runs(landing(head, number=101), landing(head, number=103, path=".github/workflows/pr.yml"))

        head = self.change_during_logs(passed)
        self.check()
        self.assertEqual(self.merges()[0][-2:], ["--match-head-commit", head])

    def test_mixed_required_failure_during_log_fetch_routes_to_ordinary_recovery(self):
        self.change_during_logs(lambda head: self.required.append(check("checks")))
        self.polls(4)
        [coder] = self.coders()
        self.assertIn("Required checks failed", coder["brief"])
        self.assertNotIn("--prepare-metadata", coder["brief"])

    def test_pending_task_rerun_during_log_fetch_defers_metadata_recovery(self):
        def rerun(head):
            self.runs(landing(head, number=101, run_attempt=2, status="queued", conclusion=None),
                      landing(head, path=".github/workflows/pr.yml"))

        self.change_during_logs(rerun)
        self.assert_waiting("landing", rounds=0)

    def test_live_metadata_workflow_defers_both_red_and_green_rows(self):
        self.approve()
        head = self.remote_sha()
        task = landing(head, number=101)
        old = landing(head, path=".github/workflows/pr.yml")
        for bucket in ("fail", "pass"):
            self.required = [check(bucket=bucket)]
            for status in ("queued", "in_progress"):
                for number in (102, 103):
                    with self.subTest(bucket=bucket, status=status, number=number):
                        pending = landing(head, number=number, path=old["path"], status=status, conclusion=None)
                        self.runs(task, old, pending)
                        self.assert_waiting("landing", rounds=0)
        self.required = [check(run=103)]
        self.runs(task, old, landing(head, number=103, path=old["path"], conclusion="failure"))
        self.polls(5)
        self.assertEqual((self.ticket().ci_rounds, len(self.coders()), self.merges()), (1, 1, []))

    def test_passing_required_row_after_partial_rerun_uses_normal_merge(self):
        self.approve()
        head = self.remote_sha()
        self.required = [check(bucket="pass")]
        self.runs(landing(head, number=101), landing(head, path=".github/workflows/pr.yml", run_attempt=2))
        self.tracking.jobs = lambda repo, run_id: [{"name": "other", "run_attempt": 2, "conclusion": "success"}]
        self.check()
        self.assertEqual(self.merges()[0][-2:], ["--match-head-commit", head])
        self.assertEqual((self.ticket().ci_rounds, self.coders()), (0, []))

    def test_unrelated_pending_runs_do_not_hide_the_failure(self):
        self.approve()
        head = self.remote_sha()
        self.required = [check()]
        self.runs(landing(head, number=101), landing(head, path=".github/workflows/pr.yml"),
                  landing(self.reviewed, number=103, path=".github/workflows/pr.yml", status="queued"),
                  landing(head, number=104, path=".github/workflows/other.yml", status="in_progress"))
        self.polls(5)
        self.assertEqual((self.ticket().ci_rounds, len(self.coders())), (1, 1))
