import os
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from threading import Event
from unittest.mock import patch

from fleet.cli.track import TrackingError, api
from fleet.loop.run.advisor import advisor_lock
from fleet.loop.run.custody import replacement_lock
from fleet.store import open_project

from .support import REPO, row
from .test_metadata_recheck import REWRITTEN_AT, check, landing
from .test_metadata_round import CorrectionCase
from .test_rounds import BRANCH


class MetadataRaceTest(CorrectionCase):
    def test_restored_body_after_synchronize_refuses_handback_even_in_the_same_second(self):
        _, owner = self.failed_metadata()
        self.body.write_text("Title: Task\n\nCorrection.")
        self.prepare(owner)
        prepared = self.pr["body"]
        self.edit("Intervening body", at=REWRITTEN_AT)
        head = self.empty_commit()
        self.runs(landing(head, REWRITTEN_AT, number=103))
        self.required = [check(bucket="pass", run=103)]
        self.edit(prepared, at=REWRITTEN_AT)
        self.pr["userContentEdits"] = {"totalCount": 3, "nodes": [{"id": "3"}]}
        code, output = self.invoke("--pushed", head, owner=owner)
        self.assertEqual(code, 1, output)
        self.assertIn("changed", output)
        self.assertEqual((self.owner(), self.merges()), (owner, []))

    def test_restored_title_after_handback_holds_landing(self):
        _, owner = self.failed_metadata()
        self.body.write_text("Title: Task\n\nCorrection.")
        head = self.correct(owner)
        self.pr["titleEdits"] = {"nodes": [{"id": "restored", "createdAt": REWRITTEN_AT}]}
        self.runs(landing(head, REWRITTEN_AT, number=103))
        self.required = [check(bucket="pass", run=103)]
        self.polls()
        self.assertIn("changed", self.ticket().blocked)
        self.assertEqual(self.merges(), [])

    def test_missing_edit_history_cannot_confirm_preparation(self):
        _, owner = self.failed_metadata()
        self.body.write_text("Title: Task\n\nCorrection.")
        write = self.github_rest

        def without_history(*args):
            result = write(*args)
            self.pr["userContentEdits"] = None
            return result

        with patch("fleet.github.client.GitHub.rest", side_effect=without_history):
            self.assertEqual(self.invoke("--prepare-metadata", owner=owner)[0], 1)
        self.assertEqual(self.owner(), owner)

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

    def metadata_rerun(self, conclusion):
        self.approve()
        head = self.remote_sha()
        task = landing(head, number=101)
        rerun = landing(head, path=".github/workflows/pr.yml", run_attempt=2, status="queued", conclusion=None)
        self.required = [check()]
        old = {"id": 7, "name": "PR metadata", "run_id": 102, "run_attempt": 1,
               "status": "completed", "conclusion": "failure"}
        jobs = [old]
        self.tracking.jobs = lambda repo, run_id: jobs if run_id == 102 else []
        self.runs(task, rerun)
        self.assert_waiting("landing", rounds=0)
        self.runs(task, rerun | {"status": "completed", "conclusion": conclusion})
        self.assert_waiting("landing", rounds=0)
        self.assertEqual((self.coders(), self.reports), ([], []))
        jobs.append(old | {"id": 8, "run_attempt": 2, "conclusion": conclusion})
        return head

    def test_completed_metadata_rerun_pass_clears_the_old_red_row(self):
        head = self.metadata_rerun("success")
        self.check()
        self.assertEqual(self.merges()[0][-2:], ["--match-head-commit", head])
        self.assertEqual((self.ticket().ci_rounds, self.coders()), (0, []))

    def test_only_the_completed_metadata_rerun_failure_spends_a_retry(self):
        self.metadata_rerun("failure")
        self.required = [check(bucket="pass")]
        self.polls(5)
        self.assertEqual((self.ticket().ci_rounds, len(self.coders()), self.merges()), (1, 1, []))
