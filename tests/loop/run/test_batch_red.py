import json
from unittest.mock import patch

from fleet.github.client import GitHubError
from fleet.loop.run.inputs import TrackingError
from fleet.store import open_project
from fleet.store.landing_batch import landing_status

from .support import REPO, row
from .test_batch_landing import BatchLandingCase
from .test_landing_slot import COLUMNS
from .test_rounds import BRANCH, run

SETUP = {"name": "Set up job", "status": "completed", "conclusion": "success"}
TESTS = {"name": "Run tests", "status": "completed", "conclusion": "failure"}
NO_RUNNER = [SETUP | {"conclusion": "failure"}, TESTS | {"conclusion": "skipped"}]


class BatchRedTest(BatchLandingCase):
    def setUp(self):
        super().setUp()
        self.job_rows = {}
        self.tracking.jobs = lambda repo, run_id: self.job_rows.get(run_id, [])
        self.tracking.ci_errors = lambda repo, sha, cursor=None: {"next": None, "jobs": [
            {"run_id": number, "name": "checks", "errors": ["expected the saved value"], "error": None}
            for number in self.job_rows]}
        self.reruns = self.enterContext(patch("fleet.github.client.GitHub.rerun_failed_jobs"))

    def add_members(self, *numbers):
        pulls = {BRANCH: self.pr | dict(headRefOid=self.reviewed)}
        for number in numbers:
            branch, name = f"task/extra-{number}", f"extra-{number}.txt"
            self.command("switch", "-c", branch, self.base)
            head = self.commit_file(name, f"task {number}\n")
            self.command("push", "origin", branch)
            self.command("switch", BRANCH)
            body = self.body.parent.parent / str(number) / "pr-body.md"
            body.parent.mkdir()
            body.write_text(f"Title: Extra {number}\n\nMore work")
            self.tracking.rows.append(
                row(number, body=f"Kind: ui\nBranch: {branch}\nOwned paths: {name}\nGate: none")
                | {"labels": [], "comments": []})
            with self.store._connection as db:
                db.execute(f"INSERT INTO tickets ({COLUMNS}) VALUES (?, ?, 'push', ?, ?, ?, 0, 'normal', ?, 'mac', "
                           "?, ?, NULL)", (REPO, number, head, branch, str(self.worktree), number,
                                           f"ctx-{number}", f"term-{number}"))
            self.store.record_owned(number, "pr", "", str(number + 20))
            self.store.record_owned(number, "remote_branch", "", branch)
            self.tracking.workflow_runs[str(number + 110)] = run(head, branch, "success", number + 110, event="push")
            pulls[branch] = self.pr | dict(headRefName=branch, headRefOid=head, number=number + 20, id=f"PR_{number + 20}",
                                           title=f"Extra {number}", body=f"Closes #{number}\n\nMore work")
        self.enterContext(patch("fleet.github.landing.LandingPulls.find", autospec=True,
                                side_effect=lambda found: pulls[found.branch]))

    def issues(self, batch):
        return [member["issue"] for member in batch["members"]]

    def pending(self, batch):
        return [[member["issue"] for member in half] for half in batch["pending_halves"]]

    def publish(self):
        self.batch_pulls = []
        while (batch := self.step())["stage"] != "checking":
            self.assertEqual(batch["blockers"], [])
        return batch

    def job(self, sample, *steps, **fields):
        return {"name": "checks", "run_id": sample["id"], "run_attempt": sample["run_attempt"], "status": "completed",
                "head_sha": sample["head_sha"], "conclusion": "failure", "steps": list(steps or (SETUP, TESTS))} | fields

    def redden(self, batch, number, *steps, job=None, **fields):
        sample = self.batch_run(batch, number, conclusion="failure", **fields)
        self.tracking.workflow_runs[str(number)] = sample
        self.job_rows[number] = [self.job(sample, *steps, **job or {})]
        self.step("checking")
        return self.step()

    def land(self, batch):
        head = batch["built_head"]
        sha = self.command("-c", "user.name=Fleet", "-c", "user.email=fleet@localhost", "commit-tree", head + "^{tree}",
                           "-p", batch["base"], "-p", head, "-m", "Batch merge", path=self.remote)
        self.command("update-ref", "refs/heads/main", sha, path=self.remote)
        tree = self.command("rev-parse", head + "^{tree}", path=self.remote)
        done = {str(member["pull"]): "done" for member in batch["members"]}
        self.store.update_batch(batch, stage="merged", receipts=batch["receipts"] | dict(tree=tree, merge=sha, members=done))
        return sha

    def test_odd_red_batch_finishes_the_left_half_then_rebuilds_the_right_on_the_latest_base(self):
        self.add_members(2, 3)
        red = self.publish()
        self.assertEqual(self.issues(red), [2, 3, 1])
        left = self.redden(red, 201)
        self.assertEqual((left["stage"], self.issues(left), self.pending(left)), ("reserved", [2, 3], [[1]]))
        retired = self.store.landing_batch(red["generation"])
        self.assertEqual(self.pending(retired), [[2, 3], [1]])
        self.assertEqual(retired["receipts"]["failure"], {"runs": [[201, 1]], "jobs": ["checks"]})
        self.assertEqual(retired["receipts"]["cleanup"]["head"], red["built_head"])
        self.assertEqual([state.ci_rounds for state in self.store.ticket_rounds(REPO).values()], [0, 0, 0])
        left = self.publish()
        sha = self.land(left)
        with patch("fleet.loop.run.batch_halves.fresh_head", return_value=None):
            held = self.step()
        self.assertEqual((held["stage"], self.pending(held), len(held["blockers"])), ("merged", [[1]], 1))
        with open_project(self.project.database) as reopened:
            self.assertEqual(reopened.landing_batch(), held)
        right = self.step("reserved")
        self.assertEqual((right["base"], self.issues(right), self.pending(right)), (sha, [1], []))
        right = self.publish()
        self.assertEqual(self.command("rev-parse", right["built_head"] + "^1", path=self.remote), sha)

    def test_repeated_failure_isolates_one_ticket_and_keeps_the_other_halves(self):
        self.add_members(2, 3)
        self.redden(self.publish(), 201)
        left = self.redden(self.publish(), 202)
        self.assertEqual((self.issues(left), self.pending(left)), ([2], [[3], [1]]))
        returned = self.redden(self.publish(), 203)
        self.assertEqual((returned["stage"], self.pending(returned)), ("returned", [[3], [1]]))
        following = self.step("reserved")
        self.assertEqual((self.issues(following), self.pending(following)), ([3], [[1]]))
        states = self.store.ticket_rounds(REPO)
        self.assertEqual({issue: (state.state, state.ci_rounds) for issue, state in states.items()},
                         {1: ("push", 0), 2: ("landing_retry", 1), 3: ("push", 0)})

    def test_base_conflict_in_a_waiting_half_keeps_the_halves_behind_it(self):
        self.add_members(2, 3)
        self.redden(self.publish(), 201)
        self.redden(self.publish(), 202)
        self.land(self.publish())
        self.command("fetch", "origin", "main")
        self.command("switch", "--detach", "FETCH_HEAD")
        self.commit_file("extra-3.txt", "a different file\n")
        self.command("push", "origin", "HEAD:main")
        self.command("switch", BRANCH)
        self.assertEqual(self.issues(self.step("reserved")), [3])
        self.step("admitted")
        routed = self.step("returned")
        self.assertEqual(self.pending(routed), [[1]])
        self.assertEqual(self.store.ticket_round(REPO, 3).state, "landing_retry")
        following = self.step("reserved")
        self.assertEqual((self.issues(following), self.pending(following)), ([1], []))

    def test_moved_base_keeps_the_saved_right_half(self):
        self.add_members(2, 3)
        self.redden(self.publish(), 201)
        left = self.publish()
        self.command("switch", "main")
        base = self.commit_file("next.txt", "next\n")
        self.command("push", "origin", "main")
        self.command("switch", BRANCH)
        rebuilt = self.step("reserved")
        self.assertGreater(rebuilt["generation"], left["generation"])
        self.assertEqual((rebuilt["base"], self.issues(rebuilt), self.pending(rebuilt)), (base, [2, 3], [[1]]))

    def test_member_changed_while_waiting_leaves_its_half_without_holding_the_rest(self):
        self.add_members(2, 3)
        self.redden(self.publish(), 201)
        left = self.redden(self.publish(), 202)
        self.assertEqual(self.pending(left), [[3], [1]])
        self.store.hold_round(self.store.ticket_round(REPO, 3), "paused")
        self.redden(self.publish(), 203)
        following = self.step("reserved")
        self.assertEqual((self.issues(following), self.pending(following)), ([1], []))

    def test_lone_red_ticket_returns_once_with_failed_jobs_exact_head_and_review_base(self):
        batch = self.publish()
        before = self.store.ticket_round(REPO, 1)
        returned = self.redden(batch, 201)
        self.assertEqual(returned["stage"], "returned")
        state = self.store.ticket_round(REPO, 1)
        self.assertEqual((state.state, state.head_sha, state.reviewed_sha, state.landing_base, state.blocked),
                         ("landing_retry", self.reviewed, self.reviewed, self.base, None))
        self.assertEqual((state.ci_rounds, state.fix_rounds), (before.ci_rounds + 1, before.fix_rounds))
        for text in (batch["built_head"], self.reviewed, "checks", "expected the saved value"):
            self.assertIn(text, state.notes)
        failure = json.loads(state.failure)
        self.assertEqual((failure["head"], failure["pulls"], failure["run"]), (self.reviewed, [16], [201, 1]))
        self.assertIsNone(self.step())
        self.assertEqual(self.store.ticket_round(REPO, 1), state)
        self.assertEqual(self.store.landing_slot(), [])
        for _ in range(3):
            self.check()
        [coder] = self.coders()
        self.assertIn(batch["built_head"], coder["brief"])

    def test_lone_ticket_red_on_the_base_waits_without_a_coder_round(self):
        batch = self.publish()
        base = run(self.base, "main", "failure", 150, event="push", path=".github/workflows/batch.yml")
        self.tracking.workflow_runs["150"] = base
        self.job_rows[150] = [self.job(base)]
        self.redden(batch, 201)
        state = self.store.ticket_round(REPO, 1)
        self.assertEqual((state.state, state.ci_rounds), ("landing_retry", 0))
        self.assertTrue(state.blocked.startswith("Waiting on: base"))

    def test_red_operator_pull_goes_to_the_operator_and_the_other_half_continues(self):
        self.command("switch", "-c", "task/operator", self.base)
        head = self.commit_file("operator.txt", "operator\n")
        self.command("push", "origin", "task/operator")
        self.command("switch", BRANCH)
        pin = dict(repository=REPO, issue=None, kind="operator", branch="task/operator", pull=22, node="PR_22",
                   head=head, base_branch="main", scope=["operator.txt"])
        with open_project(self.project.database, clock=lambda: 1) as early:
            self.assertTrue(early.adopt_pull(pin, disarm=False))
        with patch("fleet.loop.run.batch_admission.operator_problem", return_value=None):
            self.redden(self.publish(), 201)
            held = self.redden(self.publish(), 202)
            self.assertEqual((held["stage"], held["receipts"]["operator_failures"]), ("operator", {"22": head}))
            self.assertIn("checks", held["blockers"][0])
            following = self.step("reserved")
            self.assertEqual(self.issues(following), [1])
            self.assertEqual([pull["pull"] for pull in landing_status(self.project.database)["returned"]], [22])
            self.assertEqual(self.store.batch_pulls(REPO), [])
        self.assertEqual(self.store.ticket_round(REPO, 1).state, "push")

    def test_infrastructure_failure_reruns_once_per_commit_even_after_a_lost_reply(self):
        batch = self.publish()
        self.reruns.side_effect = GitHubError("lost reply")
        for held in (self.redden(batch, 201, *NO_RUNNER), self.step()):
            self.assertEqual((held["stage"], held["receipts"]["rerun"]["head"]), ("checking", batch["built_head"]))
            self.assertIn("one rerun", held["blockers"][0])
        self.reruns.assert_called_once_with(REPO, 201)
        held = self.redden(batch, 201, *NO_RUNNER, run_attempt=2)
        self.assertIn("attempt 2", held["blockers"][0])
        self.assertTrue(self.store.finish_batch(held))
        again = self.publish()
        self.assertEqual(again["built_head"], batch["built_head"])
        self.assertIn("one rerun", self.redden(again, 202, *NO_RUNNER)["blockers"][0])
        self.assertEqual(self.reruns.call_count, 1)
        self.assertEqual(self.store.ticket_round(REPO, 1).state, "push")

    def test_disabled_reruns_hold_an_infrastructure_failure(self):
        self.configure('allow_ci_rerun = false\nlanding_batch_prefix = "landing/batch/"\n'
                       'landing_batch_workflow = "batch.yml"\n')
        self.assertIn("disabled", self.redden(self.publish(), 201, *NO_RUNNER)["blockers"][0])
        self.reruns.assert_not_called()

    def test_metadata_only_failure_keeps_the_batch_and_needs_a_new_pull_request_run(self):
        self.add_members(2)
        batch = self.publish()
        held = self.redden(batch, 201, job={"name": "PR metadata"})
        self.assertEqual((held["stage"], self.issues(held), held["receipts"]["metadata_runs"]), ("checking", [2, 1], [201]))
        self.tracking.workflow_runs["201"] = self.batch_run(batch, 201, run_attempt=2)
        self.step("checking")
        self.assertIn("new pull request run", self.step()["blockers"][0])
        self.tracking.workflow_runs["202"] = self.batch_run(batch, 202)
        self.step("checking")
        self.assertEqual(self.step("tested")["built_head"], batch["built_head"])
        self.reruns.assert_not_called()

    def test_cancelled_stale_unavailable_or_ambiguous_results_hold_the_whole_batch(self):
        self.add_members(2)
        batch = self.publish()
        held = self.redden(batch, 201, job={"steps": []})
        red = self.job_rows[201]
        self.assertEqual(held["blockers"], ["Batch run 201 attempt 1 ended with failure."])
        for jobs in ([red[0] | {"run_attempt": 2, "steps": [SETUP, TESTS]}], [], [red[0] | {"conclusion": "cancelled"}]):
            with self.subTest(jobs=jobs):
                self.job_rows[201] = jobs
                self.assertEqual(self.step(), held)
        with patch.object(self.tracking, "jobs", side_effect=TrackingError("down")):
            self.assertIn("unavailable", self.step()["blockers"][0])
        self.job_rows[201] = [self.job(self.tracking.workflow_runs["201"])]
        self.command("update-ref", "refs/heads/task/extra-2", self.base, path=self.remote)
        self.assertIn("#2 head moved", self.step()["blockers"][0])
        for number, conclusion in enumerate(("cancelled", "stale", "action_required"), 202):
            self.tracking.workflow_runs[str(number)] = self.batch_run(batch, number, conclusion=conclusion)
            self.step("checking")
            held = self.step()
            self.assertEqual(held["blockers"], [f"Batch run {number} attempt 1 ended with {conclusion}."])
        self.assertEqual((held["generation"], held["stage"], held["members"]),
                         (batch["generation"], "checking", batch["members"]))
        self.assertEqual({state.state for state in self.store.ticket_rounds(REPO).values()}, {"push"})
        self.reruns.assert_not_called()

    def test_metadata_job_that_failed_at_checkout_is_rerun_without_a_repair(self):
        batch = self.publish()
        held = self.redden(batch, 201, *NO_RUNNER, job={"name": "PR metadata"})
        self.reruns.assert_called_once_with(REPO, 201)
        self.assertNotIn("metadata_runs", held["receipts"])
        self.tracking.workflow_runs["201"] = self.batch_run(batch, 201, run_attempt=2)
        self.step("checking")
        self.step("tested")

    def test_metadata_failure_beside_a_setup_failure_needs_a_new_pull_request_run(self):
        batch = self.publish()
        sample = self.batch_run(batch, 201, conclusion="failure")
        self.tracking.workflow_runs["201"] = sample
        self.job_rows[201] = [self.job(sample, name="PR metadata"), self.job(sample, *NO_RUNNER, name="web")]
        self.step("checking")
        held = self.step()
        self.assertEqual((held["stage"], held["receipts"]["metadata_runs"]), ("checking", [201]))
        self.assertNotIn("rerun", held["receipts"])
        self.reruns.assert_not_called()
        self.tracking.workflow_runs["201"] = self.batch_run(batch, 201, run_attempt=2)
        self.step("checking")
        held = self.step()
        self.assertEqual(held["stage"], "checking")
        self.assertIn("new pull request run", held["blockers"][0])
        self.tracking.workflow_runs["202"] = self.batch_run(batch, 202)
        self.step("checking")
        self.step("tested")

    def test_failed_job_with_a_blank_name_holds_the_ticket(self):
        batch = self.publish()
        for number, name in ((201, ""), (202, "  ")):
            with self.subTest(name=name):
                held = self.redden(batch, number, job={"name": name})
                self.assertEqual(held["blockers"], [f"Batch run {number} attempt 1 ended with failure."])
        state = self.store.ticket_round(REPO, 1)
        self.assertEqual((held["stage"], state.state, state.ci_rounds), ("checking", "push", 0))

    def test_stale_metadata_failure_records_no_repair(self):
        held = self.redden(self.publish(), 201, job={"name": "PR metadata", "run_attempt": 2})
        self.assertEqual(held["blockers"], ["Batch run 201 attempt 1 ended with failure."])
        self.assertNotIn("metadata_runs", held["receipts"])
        self.reruns.assert_not_called()

    def required_failure(self, *steps, state="BLOCKED", job=None):
        batch = self.publish()
        self.tracking.workflow_runs["201"] = self.batch_run(batch)
        self.step("checking")
        self.step("tested")
        self.batch_pulls[0].update(isDraft=False, mergeable="MERGEABLE", mergeStateStatus=state, baseRefOid=self.base)
        other = self.batch_run(batch, 202, conclusion="failure", path=".github/workflows/other.yml")
        self.tracking.workflow_runs["202"] = other
        self.job_rows[202] = [self.job(other, *steps, **job or {})]
        rows = [{"name": "checks", "bucket": "fail", "link": "/actions/runs/202/job/1"}]
        with (patch("fleet.github.landing.LandingPulls.required_checks", return_value=(False, rows)),
              patch("fleet.github.landing.LandingPulls.required_contexts", return_value={"checks"}),
              patch("fleet.github.landing.LandingPulls.cli") as cli):
            found = self.step()
            cli.assert_not_called()
        return found

    def test_red_required_check_is_isolated_before_the_merge(self):
        for state in ("BLOCKED", "CLEAN"):
            with self.subTest(state=state):
                self.assertEqual(self.required_failure(state=state)["stage"], "returned")
                self.assertEqual(self.store.ticket_round(REPO, 1).state, "landing_retry")
                self.assertIsNone(self.step())
                with self.store._connection as db:
                    db.execute("UPDATE tickets SET state = 'push', notes = NULL, failure = NULL WHERE issue = 1")

    def test_required_setup_failure_behind_a_blocked_pull_is_rerun(self):
        held = self.required_failure(*NO_RUNNER)
        self.assertEqual((held["stage"], held["receipts"]["rerun"]["run"]), ("tested", 202))
        self.reruns.assert_called_once_with(REPO, 202)

    def test_required_metadata_failure_behind_a_blocked_pull_records_the_repair(self):
        held = self.required_failure(job={"name": "PR metadata"})
        self.assertEqual((held["stage"], held["receipts"]["metadata_runs"]), ("tested", [202]))
        self.reruns.assert_not_called()

    def test_blocked_pull_without_a_red_check_stays_held(self):
        with patch("fleet.loop.run.batch_landing.red_runs", return_value=[]):
            held = self.required_failure()
        self.assertEqual((held["stage"], held["blockers"]), ("tested", ["The batch pull is not mergeable."]))
