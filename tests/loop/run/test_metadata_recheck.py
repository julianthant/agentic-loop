import json
from datetime import datetime, timezone
from time import time
from types import SimpleNamespace
from unittest.mock import patch

from fleet.loop.run.rounds import failure_record
from fleet.store import open_project

from .support import REPO
from .test_landing import LandingCase
from .test_rounds import BRANCH, run

BASE = time() - 300


def stamp(offset):
    return datetime.fromtimestamp(BASE + offset, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


BEFORE_AT = stamp(-60)
FAILED_AT = stamp(0)
EDITED_AT = stamp(60)
REWRITTEN_AT = stamp(120)
PASSED_AT = stamp(180)


def check(name="PR metadata", bucket="fail", at=FAILED_AT, run=102):
    return {"name": name, "bucket": bucket, "completedAt": at, "link": f"https://github.test/actions/runs/{run}/job/7"}


def job(name="PR metadata", conclusion="failure", at=FAILED_AT):
    return {"name": name, "conclusion": conclusion, "completed_at": at}


def landing(head, created=PASSED_AT, number=102, **fields):
    return run(head, number=number, created_at=created, event="pull_request", pull_requests=[{"number": 16}],
               **({"conclusion": "success"} | fields))


class MetadataRecheckTest(LandingCase):
    def setUp(self):
        super().setUp()
        self.metadata_required.return_value = True
        self.required = []
        self.gh = self.enterContext(patch("fleet.github.landing.gh", side_effect=self.run_gh))
        self.poller.commit_runs = lambda repo, sha, deadline: {"data": {}, "stale": False, "error": None}
        self.jobs_read([job()])
        self.reruns = self.enterContext(patch("fleet.github.client.GitHub.rerun_job", create=True))

    def run_gh(self, args, payload):
        stdout = json.dumps(self.required).encode() if args[1] == "checks" else b""
        return SimpleNamespace(returncode=0, stdout=stdout, stderr=b"")

    def github_rest(self, method, path, fields):
        return super().github_rest(method, path, fields) | {"updated_at": REWRITTEN_AT if method == "PATCH" else BEFORE_AT}

    def jobs_read(self, jobs, attempt=1):
        self.poller.attempt_jobs = lambda repo, run_id, asked, deadline: {
            "data": {"attempt": attempt, "jobs": jobs}, "error": None}

    def patches(self):
        return [fields for method, _, fields in self.writes if method == "PATCH"]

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

    def reasons(self):
        for _ in range(3):
            result = self.check()
        return [item["reason"] for item in result["decisions"]]

    def test_required_check_recheck_waits_for_the_edit_run_and_keeps_the_github_body(self):
        head, owner = self.old_loop_landing_failure(check())
        self.edit()
        self.push(head, owner=owner)
        self.assert_waiting("landing")
        self.assertEqual(self.pr["body"], "Closes #1\n\nCorrected on GitHub only.")
        self.required = [check(bucket="pass", at=EDITED_AT)]
        self.assert_waiting("landing")
        self.required = [check(bucket="pass", at=PASSED_AT)]
        self.runs(landing(head))
        self.check()
        [merge] = self.merges()
        self.assertEqual(merge[-2:], ["--match-head-commit", head])
        self.assertEqual((self.remote_sha(), len(self.reviewers())), (head, 1))

    def test_landing_corrects_the_draft_body_before_pushing_and_waits_for_the_edit_run(self):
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
        self.pr["lastEditedAt"] = PASSED_AT
        head = self.remote_sha()
        self.assertNotEqual(head, self.reviewed)
        self.runs(run(head, conclusion="success", number=102))
        self.required = [check()]
        self.polls(4)
        self.assertEqual((self.ticket().ci_rounds, self.coders(), self.merges(), len(self.patches())), (0, [], [], 1))
        self.required = [check(bucket="pass", at=PASSED_AT)]
        self.runs(landing(head))
        self.check()
        self.assertEqual(self.merges()[0][-2:], ["--match-head-commit", head])

    def test_a_failure_of_the_edit_run_waits_without_spending_a_retry(self):
        head, owner = self.old_loop_landing_failure(check())
        self.edit()
        self.push(head, owner=owner)
        self.required = [check(at=PASSED_AT)]
        self.runs(landing(head))
        self.polls(4)
        self.assertEqual((self.ticket().state, self.ticket().ci_rounds, len(self.leases())), ("landing", 1, 0))
        self.assertEqual(self.merges(), [])

    def stale_gate(self, *rows):
        self.approve()
        head = self.remote_sha()
        self.runs(landing(head, FAILED_AT))
        self.required = list(rows)
        self.edit()
        self.polls(4)
        self.assertEqual((self.merges(), self.ticket().ci_rounds, self.coders()), ([], 0, []))
        return head

    def test_stale_required_metadata_red_waits_for_the_edit_run_without_a_rerun_or_a_second_edit(self):
        head = self.stale_gate(check())
        self.assertEqual((len(self.patches()), self.reruns.call_count), (1, 0))
        self.required = [check(bucket="pass", at=PASSED_AT)]
        self.runs(landing(head))
        self.check()
        self.assertEqual(self.merges()[0][-2:], ["--match-head-commit", head])
        self.assertEqual((self.remote_sha(), self.ticket().ci_rounds, self.coders()), (head, 0, []))

    def test_a_delayed_matching_run_wins_over_a_later_unrelated_run(self):
        unrelated = run("", number=104, created_at=PASSED_AT, event="push", path=".github/workflows/other.yml",
                        conclusion="success")
        head = self.stale_gate(check(bucket="pass", run=104))
        self.runs(landing(head, FAILED_AT), unrelated | {"head_sha": head})
        self.polls(4)
        self.assertEqual(self.merges(), [])
        matching = landing(head, PASSED_AT, number=103, path=".github/workflows/pr.yml", action="labeled")
        self.runs(landing(head, FAILED_AT), unrelated | {"head_sha": head}, matching)
        self.required = [check(bucket="pass", at=PASSED_AT, run=103)]
        self.check()
        self.assertEqual(self.merges()[0][-2:], ["--match-head-commit", head])

    def test_a_run_for_another_pull_request_or_head_is_not_the_edit_run(self):
        head = self.stale_gate(check(bucket="pass", at=PASSED_AT))
        for fields in ({"pull_requests": [{"number": 99}]}, {"event": "workflow_dispatch"}, {"event": "push"}):
            with self.subTest(fields=fields):
                self.runs(landing(head) | fields)
                self.polls(3)
                self.assertEqual(self.merges(), [])

    def test_a_replay_of_the_old_event_is_not_the_edit_run(self):
        head = self.stale_gate(check(bucket="pass", at=PASSED_AT))
        self.runs(landing(head, FAILED_AT, run_attempt=2, run_started_at=PASSED_AT))
        self.polls(3)
        self.assertEqual((self.merges(), self.reruns.call_count), ([], 0))

    def test_a_pending_old_run_still_waits_for_the_edit_run(self):
        head = self.stale_gate(check(bucket="pending"))
        self.assertEqual(self.reasons(), [])
        self.required = [check(bucket="pass", at=PASSED_AT)]
        self.runs(landing(head))
        self.check()
        self.assertEqual(len(self.merges()), 1)

    def assert_decision_after_ten_minutes(self):
        self.assertEqual(self.reasons(), [])
        self.clock.now += 700
        self.assertEqual(self.reasons(), [
            "no PR metadata run for the edited title and body appeared on the landing head within 10 minutes"])
        self.assertEqual((self.ticket().state, self.ticket().ci_rounds, self.coders(), self.merges()),
                         ("landing", 0, [], []))
        self.assertTrue(self.pr["isDraft"])

    def test_an_absent_edit_run_behind_a_stale_red_surfaces_a_decision_after_ten_minutes(self):
        self.stale_gate(check())
        self.assert_decision_after_ten_minutes()

    def test_an_absent_edit_run_behind_a_stale_green_surfaces_a_decision_after_ten_minutes(self):
        self.stale_gate(check(bucket="pass", at=PASSED_AT))
        self.assert_decision_after_ten_minutes()

    def test_an_edit_run_that_appears_before_the_deadline_clears_the_wait(self):
        head = self.stale_gate(check(bucket="pass", at=PASSED_AT))
        self.clock.now += 200
        self.assertEqual(self.reasons(), [])
        self.runs(landing(head, stamp(self.clock.now - BASE - 5)))
        self.check()
        self.assertEqual(len(self.merges()), 1)

    def test_a_workflow_run_with_a_stale_metadata_job_waits_then_surfaces_a_decision(self):
        self.approve()
        head = self.remote_sha()
        self.runs(run(head, number=102, created_at=FAILED_AT))
        self.tracking.jobs = lambda repo, run_id: [
            {"id": 8, "name": "PR metadata", "status": "completed", "conclusion": "failure", "completed_at": PASSED_AT}]
        self.edit()
        self.polls(3)
        self.assertEqual((self.reasons(), self.ticket().state, self.coders(), self.reruns.call_count),
                         ([], "landing", [], 0))
        self.clock.now += 700
        [reason] = self.reasons()
        self.assertIn("within 10 minutes", reason)
        self.assertEqual((self.ticket().ci_rounds, self.coders()), (0, []))

    def test_an_edit_run_that_finds_the_body_red_stays_in_landing(self):
        self.approve()
        head = self.remote_sha()
        self.runs(landing(head, PASSED_AT, conclusion="failure", action="reopened"))
        self.tracking.jobs = lambda repo, run_id: [
            {"id": 8, "name": "PR metadata", "status": "completed", "conclusion": "failure"}]
        self.edit()
        self.polls(4)
        self.assertEqual((self.ticket().state, self.ticket().ci_rounds, self.coders()), ("landing", 0, []))

    def test_a_new_pr_can_land_with_metadata_from_its_landing_head(self):
        self.approve()
        self.runs(landing(self.remote_sha(), FAILED_AT))
        self.required = [check(bucket="pass")]
        self.check()
        self.assertTrue(self.merges())

    def second_landing_head(self):
        self.allow_resolution()
        self.approve()
        self.runs(run(self.remote_sha()))
        self.polls(4)
        [coder] = self.leases()
        head = self.commit_file("shared.txt", "permitted CI fix\n")
        self.command("push", "origin", BRANCH)
        self.push(head, owner=(coder.session.dispatch, coder.session.terminal))
        self.runs()
        self.check()
        self.assertEqual((self.ticket().state, self.patches()), ("landing", []))
        return head

    def test_a_second_landing_keeps_the_fleet_write_despite_later_pr_activity(self):
        head = self.second_landing_head()
        self.pr["updatedAt"] = stamp(240)
        self.required = [check(bucket="pass", at=PASSED_AT)]
        self.runs(landing(head))
        self.check()
        self.assertEqual(self.merges()[0][-2:], ["--match-head-commit", head])

    def test_a_new_head_under_an_old_write_gets_its_own_deadline(self):
        head = self.second_landing_head()
        self.runs(run(head, status="in_progress", conclusion=None))
        self.clock.now += 300
        self.assertEqual(self.reasons(), [])
        self.clock.now += 400
        self.assertIn("no PR metadata run for the edited title and body appeared on the landing head within 10 minutes",
                      self.reasons())

    def test_the_deadline_starts_when_fleet_pushes_the_landing_head(self):
        self.review_push()
        self.check()
        with open_project(self.project.database) as store, store._connection:
            store._connection.execute("UPDATE tickets SET updated_at = updated_at - 900")
        self.check()
        self.assertNotEqual(self.remote_sha(), self.reviewed)
        self.clock.now += 300
        self.assertEqual(self.reasons(), [])

    def test_empty_required_checks_still_wait_for_the_edit_run(self):
        self.stale_gate()
        self.assert_decision_after_ten_minutes()

    def test_metadata_deadline_is_independent_of_absent_or_pending_task_ci(self):
        head = self.stale_gate(check())
        self.runs()
        self.assert_decision_after_ten_minutes()
        self.runs(run(head, status="in_progress", conclusion=None))
        self.assertIn("within 10 minutes", self.reasons()[0])

    def test_stale_required_metadata_cancellation_stays_in_landing(self):
        self.stale_gate(check(bucket="cancel"))
        self.assert_decision_after_ten_minutes()

    def test_workflow_failure_with_cancelled_metadata_waits_for_an_edit_run_without_a_check_row(self):
        self.approve()
        head = self.remote_sha()
        old = run(head, number=102, created_at=FAILED_AT)
        self.runs(old)
        self.tracking.jobs = lambda repo, run_id: [job() | {"status": "completed"}]
        self.required = [check(bucket="cancel")]
        self.edit()
        self.assert_waiting("landing", rounds=0)
        self.runs(old, landing(head, number=103, path=".github/workflows/pr.yml", status="queued"))
        self.clock.now += 700
        self.assertEqual(self.reasons(), [])
        self.assert_waiting("landing", rounds=0)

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
        self.edit(at=BEFORE_AT)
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

    def test_an_existing_ticket_table_gains_the_landing_evidence_columns(self):
        with open_project(self.project.database) as store:
            store._connection.execute("ALTER TABLE tickets DROP COLUMN failure")
            store._connection.execute("ALTER TABLE tickets DROP COLUMN landing_write")
        with open_project(self.project.database) as store:
            self.assertIsNone(store.ticket_round(REPO, 1))
