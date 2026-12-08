import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch

from fleet.loop.run.rounds import failure_record
from fleet.store import open_project

from .support import REPO
from .test_landing import LandingCase
from .test_rounds import BRANCH, run

FAILED_AT = "2026-01-01T00:00:00Z"
EDITED_AT = "2026-01-01T00:01:00Z"
REWRITTEN_AT = "2026-01-01T00:02:00Z"
PASSED_AT = "2026-01-01T00:03:00Z"


def check(name="PR metadata", bucket="fail", at=FAILED_AT, run=102, started=FAILED_AT):
    return {"name": name, "bucket": bucket, "completedAt": at, "startedAt": started,
            "link": f"https://github.test/actions/runs/{run}/job/7"}


def job(name="PR metadata", conclusion="failure", at=FAILED_AT):
    return {"name": name, "conclusion": conclusion, "completed_at": at}


def landing(head, created=None, number=102, **fields):
    return run(head, number=number, created_at=created, **({"conclusion": "success"} | fields))


class MetadataRecheckTest(LandingCase):
    def setUp(self):
        super().setUp()
        self.required = []
        self.gh = self.enterContext(patch("fleet.github.landing.gh", side_effect=self.run_gh))
        self.poller.commit_runs = lambda repo, sha, deadline: {"data": {}, "stale": False, "error": None}
        self.jobs_read([job()])
        self.reruns = self.enterContext(patch("fleet.github.client.GitHub.rerun_job", create=True))

    def run_gh(self, args, payload):
        stdout = json.dumps(self.required).encode() if args[1] == "checks" else b""
        return SimpleNamespace(returncode=0, stdout=stdout, stderr=b"")

    def github_rest(self, method, path, fields):
        pull = super().github_rest(method, path, fields)
        if method == "PATCH":
            pull["lastEditedAt"] = REWRITTEN_AT
        return pull

    def jobs_read(self, jobs, attempt=1):
        self.poller.attempt_jobs = lambda repo, run_id, asked, deadline: {
            "data": {"attempt": attempt, "jobs": jobs}, "error": None}

    def live(self):
        self.allow_resolution()
        path = self.project.root / "fleet.toml"
        first, rest = path.read_text(encoding="utf-8").split("\n", 1)
        path.write_text(f'{first}\nmetadata_source = "live"\n{rest}', encoding="utf-8")

    def touches(self):
        return [fields for method, _, fields in self.writes if method == "PATCH" and fields["body"].endswith("\n")]

    def merges(self):
        return [call.args[0] for call in self.gh.call_args_list if call.args[0][1] == "merge"]

    def polls(self, count=3):
        for _ in range(count):
            self.check()

    def owner(self):
        [coder] = self.leases()
        self.progress.write_text(f"Pushed `{self.remote_sha()}`.\n", encoding="utf-8")
        return coder.session.dispatch, coder.session.terminal

    def edit(self, body="Corrected on GitHub only.", at=EDITED_AT):
        self.pr.update(body=body, lastEditedAt=at)

    def old_loop_landing_failure(self, *required, conclusion="success"):
        self.approve()
        head = self.remote_sha()
        self.runs(run(head, conclusion=conclusion, number=102))
        self.required = list(required)
        state = self.ticket()
        evidence = {"run": [102, 1]} if conclusion == "failure" else {
            "checks": [[row["name"], row["bucket"] == "fail", row["completedAt"]] for row in required]}
        with open_project(self.project.database) as store:
            self.assertTrue(store.settle_landing(state, "landing_retry", notes="Previous landing failure.",
                                                 failure=failure_record(state, "main", [16], **evidence)))
        self.polls(4)
        return head, self.owner()

    def refused(self, head, owner):
        code, output = self.invoke("--pushed", head, owner=owner)
        self.assertEqual(code, 1, output)
        self.assertIn("must push a new head", output)
        self.assertEqual(len(self.leases()), 1)

    def assert_waiting(self, state, rounds=1):
        self.polls()
        ticket = self.ticket()
        self.assertEqual((ticket.state, ticket.ci_rounds, ticket.blocked, self.leases()), (state, rounds, None, []))
        self.assertEqual(self.merges(), [])

    def test_required_check_recheck_waits_for_fresh_results_and_keeps_the_github_body(self):
        head, owner = self.old_loop_landing_failure(check())
        self.edit()
        self.push(head, owner=owner)
        self.assert_waiting("landing")
        self.assertEqual(self.pr["body"], "Closes #1\n\nCorrected on GitHub only.")
        self.required = [check(bucket="pass", at=EDITED_AT)]
        self.assert_waiting("landing")
        self.required = [check(bucket="pass", at=PASSED_AT)]
        self.runs(landing(head, PASSED_AT))
        self.check()
        [merge] = self.merges()
        self.assertEqual(merge[-2:], ["--match-head-commit", head])
        self.assertEqual(self.pr["body"], "Closes #1\n\nCorrected on GitHub only.")
        self.assertEqual((self.remote_sha(), len(self.reviewers())), (head, 1))

    def test_landing_corrects_the_draft_body_before_pushing_and_waits_out_old_metadata_red(self):
        self.draft("CLEAN")
        self.pr["body"] = "Refs #1"
        self.body.write_text("Title: Reviewed title\n\nCloses #1\n\nReviewed evidence.\n", encoding="utf-8")
        self.review_push()
        self.check()

        def write(method, path, fields):
            self.assertEqual(self.remote_sha(), self.reviewed)
            return self.github_rest(method, path, fields)

        with patch("fleet.github.client.GitHub.rest", side_effect=write):
            self.check()
        self.assertEqual(self.pr.get("title"), "Reviewed title")
        self.assertEqual(self.pr["body"], "Closes #1\n\nReviewed evidence.")
        self.assertEqual(len(self.writes), 1)
        head = self.remote_sha()
        self.assertNotEqual(head, self.reviewed)
        self.runs(run(head, conclusion="success", number=102))
        self.required = [check()]
        self.polls(4)
        self.assertEqual((self.ticket().ci_rounds, self.coders(), self.merges()), (0, [], []))
        self.assertEqual((len(self.writes), len(self.touches())), (3, 1))
        self.assertEqual(self.pr["body"], "Closes #1\n\nReviewed evidence.")
        self.reruns.assert_not_called()
        self.required = [check(bucket="pass", at=PASSED_AT)]
        self.runs(landing(head, PASSED_AT))
        self.check()
        self.assertEqual(self.merges()[0][-2:], ["--match-head-commit", head])

    def test_a_new_metadata_failure_after_the_recheck_waits_without_spending_a_retry(self):
        head, owner = self.old_loop_landing_failure(check())
        self.edit()
        self.push(head, owner=owner)
        self.required = [check(at=PASSED_AT)]
        self.runs(landing(head, PASSED_AT))
        self.polls(4)
        self.assertEqual((self.ticket().state, self.ticket().ci_rounds, len(self.leases())), ("landing", 1, 0))
        self.assertEqual((self.touches(), self.reruns.call_count), ([], 0))

    def test_stale_required_metadata_red_is_rechecked_on_the_same_head(self):
        self.approve()
        head = self.remote_sha()
        self.runs(run(head, conclusion="success", number=102))
        self.required = [check()]
        self.edit()
        self.polls(4)
        self.assertEqual((len(self.touches()), self.reruns.call_count), (1, 0))
        self.required = [check(bucket="pass", at=PASSED_AT)]
        self.runs(landing(head, PASSED_AT))
        self.check()
        self.assertEqual(self.merges()[0][-2:], ["--match-head-commit", head])
        self.assertEqual((self.remote_sha(), self.ticket().ci_rounds, self.coders()), (head, 0, []))

    def test_a_just_edited_pr_is_given_time_to_schedule_its_own_recheck(self):
        self.approve()
        self.runs(run(self.remote_sha(), conclusion="success", number=102))
        self.required = [check()]
        self.pr["lastEditedAt"] = datetime.fromtimestamp(self.clock.now, timezone.utc).isoformat()
        self.polls(4)
        self.assertEqual(self.touches(), [])
        self.clock.now += 121
        self.check()
        self.assertEqual((len(self.touches()), self.reruns.call_count), (1, 0))

    def failed_metadata_job(self, started=FAILED_AT):
        self.tracking.jobs = lambda repo, run_id: [
            {"id": 8, "name": "PR metadata", "status": "completed", "conclusion": "failure", "started_at": started,
             "completed_at": PASSED_AT}]

    def test_stale_metadata_workflow_red_gets_a_fresh_event_not_a_replay(self):
        self.approve()
        head = self.remote_sha()
        self.runs(run(head, number=102, created_at=FAILED_AT))
        self.failed_metadata_job()
        self.edit()
        self.polls(4)
        self.assertEqual((len(self.touches()), self.reruns.call_count), (1, 0))
        self.assertEqual((self.remote_sha(), self.ticket().state, self.coders()), (head, "landing", []))

    def test_live_metadata_workflow_red_reruns_only_that_job_once_while_it_propagates(self):
        self.live()
        self.approve()
        head = self.remote_sha()
        self.runs(run(head, number=102, created_at=FAILED_AT))
        self.failed_metadata_job()
        self.edit()
        self.polls(4)
        self.reruns.assert_called_once_with(REPO, 8)
        self.assertEqual((self.touches(), self.remote_sha(), self.ticket().state, self.coders()),
                         ([], head, "landing", []))

    def test_a_queued_fresh_metadata_run_is_waited_for(self):
        self.approve()
        head = self.remote_sha()
        queued = run(head, number=103, status="queued", conclusion=None, created_at=PASSED_AT,
                     path=".github/workflows/pr.yml")
        self.runs(landing(head, FAILED_AT), queued)
        self.required = [check()]
        self.edit()
        self.polls(4)
        self.assertEqual((self.touches(), self.reruns.call_count, self.merges()), ([], 0, []))

    def stale_gate(self, *rows):
        self.approve()
        head = self.remote_sha()
        self.runs(landing(head, FAILED_AT))
        self.required = list(rows)
        self.edit()
        self.polls(4)
        self.assertEqual(self.merges(), [])
        return head

    def test_an_old_green_result_does_not_satisfy_the_gate_after_the_body_was_rewritten(self):
        head = self.stale_gate(check(bucket="pass"))
        self.assertEqual((len(self.touches()), self.reruns.call_count), (1, 0))
        self.runs(landing(head, PASSED_AT))
        self.required = [check(bucket="pass", at=PASSED_AT)]
        self.check()
        self.assertEqual(self.merges()[0][-2:], ["--match-head-commit", head])

    def test_a_green_check_that_crossed_the_edit_does_not_satisfy_the_gate(self):
        self.stale_gate(check(bucket="pass", at=PASSED_AT))
        self.assertEqual(len(self.touches()), 1)

    def test_a_red_check_that_crossed_the_edit_is_still_rechecked(self):
        self.stale_gate(check(at=PASSED_AT))
        self.assertEqual(len(self.touches()), 1)

    def test_live_metadata_reruns_a_job_that_started_before_the_edit_once(self):
        self.live()
        head = self.stale_gate(check(bucket="pass", at=PASSED_AT))
        self.reruns.assert_called_once_with(REPO, "7")
        self.assertEqual(self.touches(), [])
        self.required = [check(bucket="pass", at=PASSED_AT, started=PASSED_AT)]
        self.runs(landing(head, PASSED_AT))
        self.check()
        self.assertEqual(self.merges()[0][-2:], ["--match-head-commit", head])

    def test_metadata_only_workflow_failure_stays_in_landing(self):
        self.approve()
        head = self.remote_sha()
        self.runs(run(head, number=102))
        self.tracking.jobs = lambda repo, run_id: [
            {"name": "PR metadata", "status": "completed", "conclusion": "failure"}]
        self.polls(4)
        self.assertEqual((self.ticket().state, self.ticket().ci_rounds, self.coders()), ("landing", 0, []))

    def test_red_landing_run_is_ignored_until_a_fresh_run_appears(self):
        head, owner = self.old_loop_landing_failure(conclusion="failure")
        self.edit("Closes #1\n\nFixed.")
        self.push(head, owner=owner)
        self.required = [check()]
        self.assert_waiting("landing")
        self.runs(run(head, conclusion="success", number=103))
        self.assert_waiting("landing")
        self.required = [check(bucket="pass", at=PASSED_AT, run=103)]
        self.runs(landing(head, PASSED_AT, number=103))
        self.check()
        self.assertEqual(len(self.merges()), 1)

    def test_handback_is_refused_unless_the_opening_failure_is_metadata_with_a_later_edit(self):
        head, owner = self.old_loop_landing_failure(check())
        self.refused(head, owner)
        self.edit(at="2025-12-31T23:59:00Z")
        self.refused(head, owner)
        self.edit()
        self.pr["baseRefName"] = "release"
        self.refused(head, owner)
        self.pr.update(baseRefName="main", number=17)
        self.refused(head, owner)
        self.pr["number"] = 16
        for other in (check("checks"), check(bucket="cancel")):
            with self.subTest(other=other):
                self.required = [check(), other]
                self.refused(head, owner)

    def test_mixed_opening_checks_are_refused(self):
        head, owner = self.old_loop_landing_failure(check(), check("checks"))
        self.required = [check()]
        self.edit()
        self.refused(head, owner)

    def test_cancelled_opening_check_is_refused(self):
        head, owner = self.old_loop_landing_failure(check(bucket="cancel"))
        self.required = [check()]
        self.edit()
        self.refused(head, owner)

    def test_opening_check_without_a_completion_time_is_refused(self):
        head, owner = self.old_loop_landing_failure(check(at="0001-01-01T00:00:00Z"))
        self.edit()
        self.refused(head, owner)

    def test_merge_conflict_round_is_refused(self):
        self.conflict()
        self.approve()
        owner = self.owner()
        self.pr = {"number": 16, "baseRefName": "main", "headRepository": {"nameWithOwner": REPO},
                   "lastEditedAt": EDITED_AT}
        self.refused(self.reviewed, owner)

    def task_failure(self, **fields):
        self.push(self.reviewed)
        pulls = [{"number": 16, "base": {"ref": "main"}}]
        self.runs(run(self.reviewed, **({"pull_requests": pulls} | fields)))
        self.polls(4)
        self.pr = {"number": 16, "baseRefName": "main", "headRefName": BRANCH, "body": "Fixed.",
                   "headRepository": {"nameWithOwner": REPO}, "lastEditedAt": EDITED_AT}
        return self.owner()

    def test_task_ci_recheck_ignores_the_old_run_until_a_fresh_one_appears(self):
        owner = self.task_failure()
        self.push(self.reviewed, owner=owner)
        self.assert_waiting("ci_pending")
        self.runs(run(self.reviewed, conclusion="success", number=102))
        self.check()
        self.assertEqual(self.ticket().state, "ci_green")

    def test_task_ci_handback_needs_complete_metadata_jobs_from_the_failed_attempt(self):
        owner = self.task_failure()
        for jobs, attempt in (([job(), job("checks")], 1), ([job(at=None)], 1), ([job(conclusion="cancelled")], 1),
                              ([], 1), ([job()], 2)):
            with self.subTest(jobs=jobs, attempt=attempt):
                self.jobs_read(jobs, attempt)
                self.refused(self.reviewed, owner)

    def test_task_ci_run_without_a_pull_request_on_the_base_is_refused(self):
        owner = self.task_failure(pull_requests=[{"number": 16, "base": {"ref": "release"}}])
        self.refused(self.reviewed, owner)

    def test_an_existing_ticket_table_gains_the_failure_column(self):
        with open_project(self.project.database) as store:
            store._connection.execute("ALTER TABLE tickets DROP COLUMN failure")
        with open_project(self.project.database) as store:
            self.assertIsNone(store.ticket_round(REPO, 1))
