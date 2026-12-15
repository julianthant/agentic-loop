from unittest.mock import patch

from fleet.github.checkout import git
from fleet.loop.run.batch_landing import advance
from fleet.store import open_project

from .support import REPO
from .test_batch_landing import PREFIX, BatchRunCase
from .test_rounds import BRANCH, run


class BatchConflictTest(BatchRunCase):
    def clash(self):
        self.command("switch", "main")
        self.base = self.commit_file("task.txt", "a different task\n")
        self.command("push", "origin", "main")
        self.command("switch", BRANCH)

    def evidence(self, issue, pull, head, against, path):
        return {"issue": issue, "pull": pull, "head": head, "base": self.base, "against": against, "paths": [path]}

    def second(self):
        return self.store.ticket_round(REPO, 2)

    def return_to_coder(self):
        self.clash()
        self.reach("admitted")
        self.assertIsNone(self.step())
        for _ in range(3):
            self.check()
        [coder] = self.coders()
        return coder

    def resolve_clash(self):
        [coder] = self.leases()
        self.assertEqual(git(self.worktree, "merge", "--no-edit", self.base)[0], 1)
        self.commit_file("task.txt", "combined resolution\n")
        self.command("push", "origin", BRANCH)
        head = self.remote_sha()
        self.push(head, owner=(coder.session.dispatch, coder.session.terminal))
        self.runs()
        self.check()
        return head

    def test_base_conflict_starts_one_coder_with_the_pinned_evidence(self):
        self.clash()
        batch = self.reach("admitted")
        self.assertIsNone(self.step())
        routed = self.ticket()
        self.assertEqual((routed.state, routed.landing_base, routed.reviewed_sha),
                         ("landing_retry", self.base, self.reviewed))
        self.assertEqual(routed.notes, f"Merge base {self.base} into task head {self.reviewed} and resolve:\ntask.txt")
        self.assertEqual((self.store.landing_slot(), self.batch_refs()), ([], ""))
        saved = self.store.landing_batch(batch["generation"])
        self.assertEqual(saved["receipts"],
                         {"conflicts": [self.evidence(1, 16, self.reviewed, "base", "task.txt")]})
        with open_project(self.project.database) as reopened:
            advance(self.loop, self.project)
            self.assertIsNone(reopened.landing_batch())
            self.assertIsNone(reopened.landing_batch(batch["generation"] + 1))
        self.assertEqual(self.ticket(), routed)
        for _ in range(4):
            self.check()
            self.assertIsNone(self.step())
        [coder] = self.coders()
        self.assertIn(routed.notes, coder["brief"])

    def test_allowed_resolution_carries_review_but_needs_green_ci_on_the_new_head(self):
        self.configure(f'landing_batch_prefix = "{PREFIX}"\nlanding_batch_workflow = "batch.yml"\n'
                       'landing_allow_paths = ["task.txt"]\n')
        self.return_to_coder()
        head = self.resolve_clash()
        self.assertEqual(self.ticket().state, "landing")
        self.assertEqual(self.members(), [])
        self.runs(run(head, conclusion="success", event="push"))
        self.assertEqual([member["head"] for member in self.members()], [head])
        self.assertEqual(len(self.reviewers()), 1)

    def test_changed_reviewed_patch_returns_to_ci_and_review(self):
        self.return_to_coder()
        head = self.resolve_clash()
        self.assertEqual(self.ticket().state, "ci_pending")
        self.runs(run(head, conclusion="success", event="push"))
        self.assertEqual(self.members(), [])
        for _ in range(3):
            self.check()
        self.assertEqual(self.reviewer().commit, head)

    def test_later_member_waits_for_the_earlier_one_then_is_reconsidered_on_the_new_base(self):
        other = self.add_second_member("task.txt")
        before = self.ticket()
        cut = self.reach("admitted")
        self.assertEqual([member["issue"] for member in cut["members"]], [2, 1])
        recut = self.step("reserved")
        self.assertEqual((recut["generation"], recut["base"]), (cut["generation"] + 1, self.base))
        self.assertEqual(recut["members"], cut["members"][:1])
        conflicts = [self.evidence(1, 16, self.reviewed, "member", "task.txt")]
        self.assertEqual(recut["receipts"], {"conflicts": conflicts})
        self.assertEqual((self.ticket(), self.batch_refs()), (before, ""))
        with open_project(self.project.database) as reopened:
            self.assertEqual(reopened.landing_batch(), recut)
        for stage in ("admitted", "built", "published", "checking"):
            batch = self.step(stage)
        self.assertEqual(batch["receipts"]["conflicts"], conflicts)
        self.assertNotIn(self.reviewed, self.opened["body"])
        self.assertEqual(self.command("rev-parse", f"{batch['built_head']}^2", path=self.remote), other)
        self.assertEqual((self.ticket(), self.leases()), (before, []))
        self.command("push", "origin", f"{batch['built_head']}:main", path=self.project.root)
        self.assertTrue(self.store.finish_batch(self.store.update_batch(batch, stage="merged")))
        self.tracking.rows[1]["state"] = "closed"
        self.base = self.remote_sha("main")
        rebuilt = self.step("reserved")
        self.assertEqual(([member["issue"] for member in rebuilt["members"]], rebuilt["base"]), ([1], self.base))
        self.step("admitted")
        self.assertIsNone(self.step())
        self.assertEqual((self.ticket().state, self.ticket().landing_base), ("landing_retry", self.base))

    def test_released_batch_defers_the_same_member_again(self):
        self.add_second_member("task.txt")
        before = self.ticket()
        for _ in range(2):
            self.reach("admitted")
            recut = self.step("reserved")
            self.assertEqual([member["issue"] for member in recut["members"]], [2])
            self.assertTrue(self.store.finish_batch(recut))
        self.assertEqual((self.ticket(), self.batch_refs()), (before, ""))

    def test_base_conflict_leaves_the_unrelated_member_in_the_batch(self):
        head = self.add_second_member("shared.txt", f"{self.base}^")
        before = self.ticket()
        cut = self.reach("admitted")
        recut = self.step("reserved")
        self.assertEqual(recut["members"], cut["members"][1:])
        self.assertEqual(recut["receipts"], {"conflicts": [self.evidence(2, 17, head, "base", "shared.txt")]})
        self.assertEqual((self.ticket(), self.second().state), (before, "landing_retry"))
        for stage in ("admitted", "built", "published", "checking"):
            self.step(stage)

    def test_all_members_conflicting_publishes_no_batch(self):
        self.clash()
        self.add_second_member("shared.txt", f"{self.base}^^")
        batch = self.reach("admitted")
        self.assertEqual(len(batch["members"]), 2)
        for _ in range(3):
            self.assertIsNone(self.step())
        self.assertEqual((self.ticket().state, self.second().state), ("landing_retry", "landing_retry"))
        self.assertEqual((self.ticket().ci_rounds, self.second().ci_rounds), (1, 1))
        self.assertIsNone(self.store.landing_batch(batch["generation"] + 1))
        self.assertEqual((self.store.landing_slot(), self.batch_refs(), self.posts), ([], "", 0))

    def test_ambiguous_git_failure_routes_nothing(self):
        self.clash()
        batch = self.reach("admitted")
        before = self.ticket()

        def broken(path, *args, **kwargs):
            return (128, "failed") if "merge-tree" in args else git(path, *args, **kwargs)

        with patch("fleet.github.batch.git", broken):
            for _ in range(2):
                held = self.step()
                self.assertEqual((held["generation"], held["stage"]), (batch["generation"], "admitted"))
                self.assertEqual(held["blockers"], ["Evidence for the admitted batch is unavailable."])
        self.assertEqual((self.ticket(), self.leases()), (before, []))

    def test_moved_member_head_or_base_holds_the_conflict(self):
        self.clash()
        batch = self.reach("admitted")
        before = self.ticket()
        self.commit_file("task.txt", "moved after admission\n")
        self.command("push", "origin", BRANCH)
        for _ in range(2):
            held = self.step()
            self.assertEqual((held["stage"], held["members"]), ("admitted", batch["members"]))
            self.assertEqual(held["blockers"], ["#1 head moved or is unavailable. Rebuild before routing its conflict."])
        self.command("push", "--force", "origin", f"{self.reviewed}:refs/heads/{BRANCH}")
        with patch("fleet.loop.run.batch_landing.fresh_head",
                   side_effect=lambda repo, branch: "f" * 40 if branch == "main" else self.remote_sha(branch)):
            self.assertIn("Base moved", self.step()["blockers"][0])
        self.open_lease(age=0)
        self.assertIn("Reserved rounds changed", self.step()["blockers"][0])
        self.assertEqual(self.ticket(), before)
