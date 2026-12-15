from unittest.mock import patch

from fleet.github.checkout import GitTimeout
from fleet.github.client import GitHubError
from fleet.github.landing import LandingGit
from fleet.loop.run.batch_admission import admit, candidates
from fleet.loop.run.landing import advance_landing
from fleet.store import open_project

from .support import REPO, row
from .test_landing import LandingCase
from .test_landing_slot import COLUMNS
from .test_rounds import BRANCH, run


class BatchAdmissionCase(LandingCase):
    def setUp(self):
        super().setUp()
        self.review_push()
        self.runs(run(self.reviewed, conclusion="success", event="push"))
        self.draft("CLEAN")
        self.pr.update(state="OPEN", title="Reviewed task evidence", body="Closes #1\n\nReviewed task evidence.")
        self.row = self.tracking.rows[0]
        self.row.update(labels=[], comments=[])
        self.row["body"] += "\nOwned paths: task.txt\nGate: none"
        self.store = self.enterContext(open_project(self.project.database))
        self.store.record_owned(1, "pr", "", "16")

    def members(self):
        return candidates(self.loop, self.project, self.store, self.base)

    def add_second_member(self, name="other.txt", start=None, head=None):
        branch = "task/b"
        self.command("switch", "-c", branch, head or start or self.base)
        other = head or self.commit_file(name, "second task\n")
        self.command("push", "origin", branch)
        self.command("switch", BRANCH)
        body = self.body.parent.parent / "2" / "pr-body.md"
        body.parent.mkdir()
        body.write_text("Title: Other\n\nSecond task")
        self.tracking.rows.append(row(2, body=f"Kind: ui\nBranch: task/b\nOwned paths: {name}\nGate: none")
                                  | {"labels": [], "comments": []})
        with self.store._connection as db:
            db.execute(f"INSERT INTO tickets ({COLUMNS}) VALUES (?, 2, 'push', ?, ?, ?, 0, 'normal', 1, 'mac', "
                       "'ctx-2', 'term-2', NULL)", (REPO, other, branch, str(self.worktree)))
        self.store.record_owned(2, "pr", "", "17")
        self.store.record_owned(2, "remote_branch", "", branch)
        self.runs(run(self.reviewed, conclusion="success", event="push"), run(other, branch, "success", 102, event="push"))
        second = self.pr | dict(headRefName=branch, headRefOid=other, number=17, id="PR_17",
                                title="Other", body="Closes #2\n\nSecond task")
        first = self.pr | dict(headRefOid=self.reviewed)
        self.enterContext(patch("fleet.github.landing.LandingPulls.find", autospec=True,
                                side_effect=lambda pulls: second if pulls.branch == branch else first))
        return other


class BatchAdmissionTest(BatchAdmissionCase):
    def test_requires_positive_evidence_for_the_exact_owned_pull(self):
        [member] = self.members()
        self.assertEqual((member["issue"], member["head"], member["pull"]), (1, self.reviewed, 16))
        for field, value in (("number", 17), ("state", "CLOSED"), ("headRefOid", self.base),
                             ("baseRefName", "other"), ("headRefName", "other"), ("body", "old"),
                             ("title", "old"), ("headRepository", None)):
            with self.subTest(field=field):
                prior = self.pr.copy()
                self.pr[field] = value
                self.assertEqual(self.members(), [])
                self.pr = prior
        self.runs(run(self.reviewed, conclusion="failure"))
        self.assertEqual(self.members(), [])
        self.runs()
        self.assertEqual(self.members(), [])

    def reserve(self):
        return self.store.start_batch(REPO, self.base, self.members(), "cut")

    def check_batch(self, batch):
        return admit(self.loop, self.project, self.store, batch)

    def test_disarms_before_assembly_and_holds_on_rearm_before_merge(self):
        self.pr["autoMergeRequest"] = {"enabledAt": "today"}
        batch = self.reserve()
        with patch("fleet.github.landing.LandingPulls.cli",
                   side_effect=lambda *args: self.pr.update(autoMergeRequest=None)) as cli:
            admitted = self.check_batch(batch)
            self.assertEqual(admitted["stage"], "admitted")
            tested = self.store.update_batch(admitted, stage="tested", built_head="a" * 40)
            self.pr["autoMergeRequest"] = {"enabledAt": "later"}
            self.assertIsNone(self.check_batch(tested))
            cli.assert_called_once_with("merge", 16, "--disable-auto")
        held = self.store.landing_batch()
        self.assertEqual(held["members"], batch["members"])
        self.assertTrue(held["blockers"])
        self.pr["autoMergeRequest"] = None
        self.assertEqual(self.check_batch(held)["stage"], "merge_ready")

    def test_lost_reply_needs_positive_confirmation_and_never_replays_the_write(self):
        self.pr["autoMergeRequest"] = {"enabledAt": "today"}
        batch = self.reserve()
        with patch("fleet.github.landing.LandingPulls.cli", side_effect=GitHubError("lost")) as cli:
            self.assertIsNone(self.check_batch(batch))
            self.assertIsNone(self.check_batch(self.store.landing_batch()))
            self.assertEqual(cli.call_count, 1)
        self.pr.pop("autoMergeRequest")
        self.assertIsNone(self.check_batch(self.store.landing_batch()))
        self.pr["autoMergeRequest"] = None
        self.assertEqual(self.check_batch(self.store.landing_batch())["stage"], "admitted")

    def test_both_passes_reject_drift_or_missing_evidence(self):
        batch = self.reserve()
        for stage in ("reserved", "tested"):
            for change in ({"state": "closed"}, {"labels": [{"name": "held"}]}, {"blocked_by_stale": True},
                           {"blocked_by": [{"number": 2, "state": "OPEN"}]}, {"comments": None},
                           {"body": self.row["body"].replace("Gate: none", "Gate: operator")},
                           {"body": self.row["body"].replace("task.txt", "other.txt")}):
                with self.subTest(stage=stage, change=change), patch.dict(self.row, change):
                    self.assertIsNone(self.check_batch(batch))
                    batch = self.store.landing_batch()
                    self.assertTrue(batch["blockers"])
            self.runs()
            self.assertIsNone(self.check_batch(batch))
            self.runs(run(self.reviewed, conclusion="success", event="push"))
            passed = self.check_batch(self.store.landing_batch())
            if stage == "reserved":
                batch = self.store.update_batch(passed, stage="tested", built_head="a" * 40)
            else:
                self.assertEqual(passed["stage"], "merge_ready")

    def test_stale_revision_or_conflicting_ownership_cannot_write(self):
        self.pr["autoMergeRequest"] = {"enabledAt": "today"}
        batch = self.reserve()
        current = self.store.update_batch(batch, attempt=1)
        with patch("fleet.github.landing.LandingPulls.cli") as cli:
            self.assertIsNone(self.check_batch(batch))
            self.assertEqual(self.store.landing_batch(), current)
            self.store.record_owned(2, "pr", "", "16")
            self.assertIsNone(self.check_batch(current))
            cli.assert_not_called()

    def test_tested_pair_keeps_both_members_when_the_second_gets_a_lease(self):
        self.add_second_member()
        batch = self.reserve()
        self.assertEqual([item["issue"] for item in batch["members"]], [2, 1])
        admitted = self.check_batch(batch)
        tested = self.store.update_batch(admitted, stage="tested", built_head="a" * 40)
        self.open_lease(age=0)
        self.assertIsNone(self.check_batch(tested))
        self.assertEqual(self.store.landing_batch()["members"], batch["members"])

    def test_git_timeout_isolated_during_selection_and_holds_each_admission_pass(self):
        self.add_second_member()
        fetch = LandingGit.fetch_base

        def slow_fetch(git, base):
            if git.branch == "task/b":
                raise GitTimeout("git fetch", 120)
            return fetch(git, base)

        batch = self.reserve()
        for stage in ("reserved", "tested"):
            with self.subTest(stage=stage), patch.object(LandingGit, "fetch_base", slow_fetch):
                self.assertEqual([item["issue"] for item in self.members()], [1])
                self.assertIsNone(self.check_batch(batch))
                held = self.store.landing_batch()
                self.assertEqual(held["stage"], stage)
                self.assertEqual(held["members"], batch["members"])
                self.assertEqual(held["blockers"], ["#2 admission evidence unavailable."])
            if stage == "reserved":
                batch = self.store.update_batch(self.check_batch(held), stage="tested", built_head="a" * 40)

    def test_review_carry_requires_equivalent_tree_and_a_published_push(self):
        self.command("merge", "--no-edit", self.base)
        head = self.command("rev-parse", "HEAD")
        self.command("push", "origin", BRANCH)
        self.assertTrue(self.store.enter_landing(self.ticket(), "landing", head=head, base=self.base))
        self.runs(run(head, conclusion="success", event="push"))
        [member] = self.members()
        self.assertEqual(member["head"], head)
        batch = self.reserve()
        with patch("fleet.github.landing.LandingPulls.enable") as enable:
            advance_landing(self.loop, self.project, self.ticket())
            enable.assert_not_called()
        with self.store._connection as db:
            db.execute("UPDATE verdicts SET routed = 0 WHERE issue = 1")
        self.assertIsNone(self.check_batch(batch))
        with self.store._connection as db:
            db.execute("UPDATE verdicts SET routed = 1 WHERE issue = 1")
        changed = self.commit_file("task.txt", "not reviewed\n")
        self.command("push", "origin", BRANCH)
        self.runs(run(changed, conclusion="success", event="push"))
        with self.store._connection as db:
            db.execute("UPDATE tickets SET head_sha = ? WHERE issue = 1", (changed,))
        self.assertEqual(self.members(), [])

    def test_skip_cannot_replace_task_success_and_manual_runs_are_not_task_proof(self):
        with self.store._connection as db:
            db.execute("INSERT INTO ci_skips VALUES (?, 1, ?, 'reason', 'comment', 1)", (REPO, self.reviewed))
        self.runs()
        self.assertEqual(self.members(), [])
        self.runs(run(self.reviewed, conclusion="success", event="workflow_dispatch"))
        self.assertEqual(self.members(), [])

    def test_required_metadata_needs_a_passing_check_on_the_current_run(self):
        self.metadata_required.return_value = True
        with patch("fleet.github.landing.LandingPulls.required_checks") as checks:
            checks.return_value = False, []
            self.assertEqual(self.members(), [])
            check = {"name": "PR metadata", "bucket": "pass", "link": "/actions/runs/101/job/2"}
            checks.return_value = False, [check]
            self.assertEqual(len(self.members()), 1)
            check["bucket"] = "fail"
            self.assertEqual(self.members(), [])

    def test_missing_branch_gate_and_wrong_task_prefix_fail_closed(self):
        for line in ("Branch:", "Gate:"):
            with patch.dict(self.row, body="\n".join(
                    text for text in self.row["body"].splitlines() if not text.startswith(line))):
                self.assertEqual(self.members(), [])
        with self.store._connection as db:
            db.execute("UPDATE tickets SET branch = 'other/a' WHERE issue = 1")
        self.row["body"] = self.row["body"].replace("task/a", "other/a")
        self.assertEqual(self.members(), [])

    def test_pending_operator_hold_blocks_even_before_card_update(self):
        batch = self.reserve()
        operation = self.store.begin_operator_hold(1)
        self.assertEqual(self.members(), [])
        self.assertIsNone(self.check_batch(batch))
        self.store.settle_hold(1, operation, True)
        self.assertIsNone(self.check_batch(self.store.landing_batch()))

    def test_base_drift_before_or_during_inspection_requires_rebuild_in_both_passes(self):
        fetch = LandingGit.fetch_base

        def advance_base():
            self.command("switch", "main")
            self.commit_file("advance.txt", self.base)
            self.command("push", "origin", "main")
            self.command("switch", BRANCH)

        def advance_during_fetch(git, base):
            advance_base()
            return fetch(git, base)

        for stage in ("reserved", "tested"):
            for timing in ("before", "during"):
                with self.subTest(stage=stage, timing=timing):
                    self.base = self.remote_sha("main")
                    batch = self.store.start_batch(REPO, self.base, self.members(), f"{stage}-{timing}")
                    if stage == "tested":
                        batch = self.store.update_batch(self.check_batch(batch), stage=stage, built_head="a" * 40)
                    if timing == "before":
                        advance_base()
                    with patch.object(LandingGit, "fetch_base", autospec=True, side_effect=advance_during_fetch) as read:
                        self.assertIsNone(self.check_batch(batch))
                        self.assertEqual(read.call_count, int(timing == "during"))
                    held = self.store.landing_batch()
                    self.assertEqual(held["stage"], stage)
                    self.assertEqual(held["members"], batch["members"])
                    self.assertEqual(held["blockers"], ["Base moved or unavailable. Rebuild before landing."])
                    self.assertTrue(self.store.finish_batch(held))
