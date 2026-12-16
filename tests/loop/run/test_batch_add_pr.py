import io
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from hashlib import sha256
from unittest.mock import patch

from fleet.cli import main
from fleet.github.client import GitHubError
from fleet.loop.run.batch_admission import admit, candidates, operator_failure
from fleet.loop.run.batch_landing import advance
from fleet.store import open_project
from fleet.store.landing_batch import landing_status

from .support import REPO
from .test_landing import LandingCase
from .test_rounds import run


class BatchAddTest(LandingCase):
    def setUp(self):
        super().setUp()
        self.store = self.enterContext(open_project(self.project.database))
        self.store.set_operator_digest(sha256(b"private").hexdigest())
        self.enterContext(patch.dict("os.environ", {"FLEET_OPERATOR_TOKEN": "private", "FLEET_ROLE": "",
                                                   "ORCA_AGENT_LAUNCH_TOKEN": "", "FLEET_ISSUE": "",
                                                   "FLEET_DISPATCH_ID": ""}))
        self.enterContext(patch("fleet.cli.start.controls", return_value=self.loop))
        self.loop.project = self.project
        config = self.project.root / "fleet.toml"
        config.write_text('landing_batch_prefix = "landing/"\nlanding_batch_workflow = "ci.yml"\n' + config.read_text())
        self.branch = "task/extra"
        self.command("switch", "-c", self.branch, self.base)
        self.head = self.commit_file("extra.txt", "extra\n")
        self.command("push", "origin", self.branch)
        self.runs(run(self.head, self.branch, "success", event="push"))
        self.draft("CLEAN")
        self.review = dict(id="R1", state="APPROVED", authorAssociation="MEMBER", commit={"oid": self.head})
        self.pr.update(state="OPEN", headRefName=self.branch, headRefOid=self.head, isDraft=False,
                       labels={"nodes": [], "pageInfo": {"hasNextPage": False}},
                       authorAssociation="MEMBER", reviewDecision="APPROVED", mergeable="MERGEABLE",
                       closingIssuesReferences={"totalCount": 0}, latestOpinionatedReviews={
                           "nodes": [self.review], "pageInfo": {"hasNextPage": False}})
        self.enterContext(patch("fleet.github.landing.LandingPulls.required_checks", return_value=(False, [])))

    def add(self, scope="extra.txt", repo=REPO):
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            return main(["batch", "add-pr", "16", "--repo", repo, "--branch", self.branch,
                         "--head", self.head, "--scope", scope, "--project", str(self.project.root)])

    def members(self):
        return candidates(self.loop, self.project, self.store, self.base)

    def test_operator_only_exact_head_disarmed_once_then_rechecked_in_both_passes(self):
        self.pr["autoMergeRequest"] = {"enabledAt": "today"}
        with patch("fleet.github.landing.LandingPulls.cli",
                   side_effect=lambda *args: self.pr.update(autoMergeRequest=None)) as cli:
            for env in ({"FLEET_ROLE": "coder"}, {"FLEET_ROLE": "reviewer"}, {"FLEET_OPERATOR_TOKEN": "wrong"}):
                with patch.dict("os.environ", env):
                    self.assertEqual(self.add(), 1)
            self.assertEqual(self.add(repo="other/app"), 1)
            self.assertEqual(self.add(scope="other.txt"), 1)
            for change in ({"headRepository": None}, {"headRefOid": self.base}, {"baseRefName": "other"},
                           {"authorAssociation": "NONE"}, {"closingIssuesReferences": {"totalCount": 1}},
                           {"latestOpinionatedReviews": None}, {"autoMergeRequest": "unknown"}):
                with patch.dict(self.pr, change):
                    self.assertEqual(self.add(), 1)
            cli.assert_not_called()
            self.assertEqual(self.add(), 0)
            self.assertEqual(self.add(), 0)
            cli.assert_called_once_with("merge", 16, "--disable-auto")
        [pin] = self.members()
        self.assertEqual((pin["issue"], pin["pull"], pin["head"]), (None, 16, self.head))
        batch = self.store.start_batch(REPO, self.base, [pin], "cut")
        self.assertEqual(self.add(), 1)
        self.assertEqual(self.store.landing_batch(), batch)
        for stage in ("reserved", "tested"):
            with patch.dict(self.review, commit={"oid": self.base}):
                self.assertIsNone(admit(self.loop, self.project, self.store, batch))
            held = self.store.landing_batch()
            self.assertIn("operator", held["blockers"][0])
            self.assertEqual(held["members"], [pin])
            passed = admit(self.loop, self.project, self.store, held)
            if stage == "reserved":
                batch = self.store.update_batch(passed, stage="tested", built_head="a" * 40)
            else:
                self.assertEqual(passed["stage"], "merge_ready")
        self.assertEqual(self.store.ticket_rounds(REPO), {})
        self.assertEqual(self.writes, [])

    def test_uncertain_disarm_requires_confirmation_without_replay(self):
        self.pr["autoMergeRequest"] = {"enabledAt": "today"}
        with patch("fleet.github.landing.LandingPulls.cli", side_effect=GitHubError("lost")) as cli:
            self.assertEqual(self.add(), 1)
            self.pr["title"] = "Change evidence during uncertain disarm"
            self.assertEqual(self.add(), 1)
            self.assertEqual(self.members(), [])
            self.pr["autoMergeRequest"] = None
            self.assertEqual(self.add(), 0)
            self.assertEqual(cli.call_count, 1)
        self.assertEqual(len(self.members()), 1)

    def test_ineligible_or_ticket_owned_heads_cannot_enter_the_queue(self):
        for change in ({"body": "Fixes #42"}, {"mergeable": "CONFLICTING"}, {"reviewDecision": "CHANGES_REQUESTED"},
                       {"labels": {"nodes": [{"name": "held"}], "pageInfo": {"hasNextPage": False}}}):
            with self.subTest(change=change), patch.dict(self.pr, change):
                self.assertEqual(self.add(), 1)
        with patch.dict(self.tracking.rows[0], body=f"Branch: {self.branch}"):
            self.assertEqual(self.add(), 1)
        with patch.object(self, "branch", "feature/uncovered"):
            self.assertEqual(self.add(), 1)
        self.runs(run(self.head, self.branch, "success", event="workflow_dispatch"))
        self.assertEqual(self.add(), 1)
        self.runs(run(self.head, self.branch, "success", event="push"))
        self.store.record_owned(1, "pr", "", "16")
        self.assertEqual(self.add(), 1)
        self.assertEqual(self.store.batch_pulls(REPO), [])

    def test_operator_outcomes_hold_only_the_pinned_generation(self):
        self.assertEqual(self.add(), 0)
        [pin] = self.members()
        leases = [replace(lease, age_seconds=0) for lease in self.leases()]
        batch = self.store.start_batch(REPO, self.base, [pin], "cut")
        self.assertIsNone(operator_failure(self.store, batch, self.base, "conflict"))
        for reason in ("conflict", "failed checks"):
            held = operator_failure(self.store, batch, self.head, reason)
            self.assertIn("operator PR #16", held["blockers"][0])
            self.assertIn(self.head, held["blockers"][0])
            self.assertIn(reason, held["blockers"][0])
            self.assertIsNone(operator_failure(self.store, batch, self.head, reason))
            self.assertIsNone(admit(self.loop, self.project, self.store, held))
            batch = held
        self.assertEqual([replace(lease, age_seconds=0) for lease in self.leases()], leases)
        self.assertEqual(self.writes, [])
        self.assertEqual(self.store.ticket_rounds(REPO), {})
        self.assertTrue(self.store.finish_batch(batch))
        self.assertEqual(self.members(), [])
        self.head = self.commit_file("extra.txt", "corrected\n")
        self.command("push", "origin", self.branch)
        self.pr.update(headRefOid=self.head)
        self.review.update(id="R2", commit={"oid": self.head})
        self.runs(run(self.head, self.branch, "success", event="push"))
        self.assertEqual(self.members(), [])
        self.assertEqual(self.add(), 0)
        [corrected] = self.members()
        self.assertEqual(corrected["head"], self.head)
        self.assertIsNone(self.store.start_batch(REPO, self.base, [pin], "replay"))
        self.assertIsNotNone(self.store.start_batch(REPO, self.base, [corrected], "fixed"))
        self.assertEqual(self.store.landing_batch(batch["generation"]), batch)

    def test_release_after_base_move_rebuilds_with_the_same_operator_pin(self):
        self.assertEqual(self.add(), 0)
        [pin] = self.members()
        batch = self.store.start_batch(REPO, self.base, [pin], "cut")
        self.command("switch", "main")
        self.base = self.commit_file("next.txt", "next\n")
        self.command("push", "origin", "main")
        self.assertIsNone(admit(self.loop, self.project, self.store, batch))
        self.assertFalse(self.store.finish_batch(batch))
        self.assertTrue(self.store.finish_batch(self.store.landing_batch()))
        self.assertEqual(self.members(), [pin])
        rebuilt = self.store.start_batch(REPO, self.base, [pin], "rebuild")
        self.assertGreater(rebuilt["generation"], batch["generation"])
        self.assertEqual(admit(self.loop, self.project, self.store, rebuilt)["stage"], "admitted")

    def test_ci_rerun_before_cut_needs_explicit_refresh(self):
        self.assertEqual(self.add(), 0)
        [before] = self.members()
        self.runs(run(self.head, self.branch, "success", event="push", run_attempt=2))
        self.assertEqual(self.members(), [])
        self.assertIn("operator PR #16", self.logs[-1])
        self.assertIn("attempt", self.logs[-1])
        self.assertEqual(landing_status(self.project.database)["queued"], [before])
        self.assertEqual(self.add(), 0)
        [after] = self.members()
        self.assertEqual(after["attempt"], 2)
        self.assertEqual(self.add(), 0)
        self.assertEqual(self.members(), [after])
        self.assertIsNone(self.store.start_batch(REPO, self.base, [before], "stale"))
        batch = self.store.start_batch(REPO, self.base, [after], "current")
        self.assertIsNotNone(batch)
        self.pr["title"] = "Edit during a batch"
        self.assertEqual(self.add(), 1)
        self.assertEqual(self.store.landing_batch(), batch)
        self.assertTrue(self.store.finish_batch(self.store.update_batch(batch, stage="merged")))
        self.assertEqual(self.store.batch_pulls(REPO), [])

    def advance(self, *stages):
        for stage in stages:
            advance(self.loop, self.project)
            batch = self.store.landing_batch()
            self.assertEqual((batch["stage"], batch["blockers"]), (stage, []))
        return batch

    def test_batch_run_publishes_an_operator_member_and_names_its_pull(self):
        self.assertEqual(self.add(), 0)
        batch = self.advance("reserved", "admitted", "built", "published")
        self.assertEqual(self.remote_sha(batch["branch"]), batch["built_head"])
        with (patch("fleet.github.landing.LandingPulls.history", return_value=[]),
              patch("fleet.github.landing.LandingPulls.create") as create):
            advance(self.loop, self.project)
        create.assert_called_once()
        title, body = create.call_args.args
        self.assertTrue(title.endswith(": operator PR #16"))
        self.assertIn(f"1. operator PR #16 at `{self.head}`", body)
        self.assertNotIn("None", body)

    def test_batch_run_returns_a_conflicting_operator_head_to_the_operator(self):
        self.command("switch", "-C", self.branch, f"{self.base}^")
        self.head = self.commit_file("shared.txt", "conflicting extra\n")
        self.command("push", "--force", "origin", self.branch)
        self.pr.update(headRefOid=self.head)
        self.review.update(commit={"oid": self.head})
        self.runs(run(self.head, self.branch, "success", event="push"))
        self.assertEqual(self.add(scope="shared.txt"), 0)
        admitted = self.advance("reserved", "admitted")
        ref = f"refs/heads/{self.branch}"
        self.command("update-ref", ref, self.base, path=self.remote)
        advance(self.loop, self.project)
        held = self.store.landing_batch()
        self.assertEqual((held["stage"], held["receipts"], held["members"]), ("admitted", {}, admitted["members"]))
        self.assertIn("operator PR #16 head moved", held["blockers"][0])
        self.command("update-ref", ref, self.head, path=self.remote)
        advance(self.loop, self.project)
        held = self.store.landing_batch()
        self.assertEqual((held["stage"], held["built_head"], held["branch"]), ("operator", None, None))
        self.assertEqual(held["blockers"], ["operator PR #16 conflicts with the base: shared.txt"])
        self.assertEqual(held["receipts"], {"operator_failures": {"16": self.head}})
        advance(self.loop, self.project)
        self.assertEqual(self.store.landing_batch(), held)
