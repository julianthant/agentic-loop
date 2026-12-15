from unittest.mock import patch

from fleet.github.checkout import git
from fleet.loop.run.batch_admission import awaiting, candidates
from fleet.loop.run.batch_landing import advance
from fleet.store import open_project
from fleet.store.landing_batch import landing_status

from .support import REPO
from .test_batch_landing import PREFIX, BatchRunCase
from .test_rounds import BRANCH, run


class BatchConflictTest(BatchRunCase):
    def clash(self):
        self.command("switch", "main")
        self.base = self.commit_file("task.txt", "a different task\n")
        self.command("push", "origin", "main")
        self.command("switch", BRANCH)

    def evidence(self, issue, pull, head, against, path, earlier=None):
        return {"earlier": earlier, "issue": issue, "pull": pull, "head": head, "base": self.base, "against": against, "paths": [path]}

    def second(self):
        return self.store.ticket_round(REPO, 2)

    def land(self, batch):
        self.command("push", "origin", f"{batch['built_head']}:main", path=self.project.root)
        self.assertTrue(self.store.finish_batch(self.store.update_batch(batch, stage="merged")))
        self.tracking.rows[1]["state"] = "closed"
        self.base = self.remote_sha("main")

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
        conflicts = [self.evidence(1, 16, self.reviewed, "member", "task.txt", {"issue": 2, "pull": 17, "branch": "task/b", "head": other})]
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
        self.land(batch)
        rebuilt = self.step("reserved")
        self.assertEqual(([member["issue"] for member in rebuilt["members"]], rebuilt["base"]), ([1], self.base))
        self.step("admitted")
        self.assertIsNone(self.step())
        self.assertEqual((self.ticket().state, self.ticket().landing_base), ("landing_retry", self.base))

    def test_released_deferral_holds_while_the_earlier_member_is_ineligible(self):
        other = self.add_second_member("task.txt")
        before = self.ticket()
        self.reach("admitted")
        self.assertTrue(self.store.finish_batch(self.step("reserved")))
        with patch.dict(self.tracking.rows[1], labels=[{"name": "held"}]), open_project(self.project.database) as reopened:
            for _ in range(2):
                advance(self.loop, self.project)
                self.assertIsNone(reopened.landing_batch())
            self.assertEqual(candidates(self.loop, self.project, reopened, self.base), [])
        batch = self.reach("checking")
        self.assertEqual([member["head"] for member in batch["members"]], [other])
        self.assertEqual(self.ticket(), before)
        self.land(batch)
        rebuilt = self.step("reserved")
        self.assertEqual(([member["issue"] for member in rebuilt["members"]], rebuilt["base"]), ([1], self.base))

    def test_deferral_waits_for_an_operator_pull_to_close(self):
        earlier = dict(issue=None, pull=30, branch="task/extra", head="3" * 40)
        with patch("fleet.github.landing.LandingPulls.history") as history:
            for pulls, waiting in (([], True), ([{"number": 30, "state": "OPEN"}], True),
                                   ([{"number": 31, "state": "MERGED"}], True), ([{"number": 30, "state": "MERGED"}], False)):
                with self.subTest(pulls=pulls):
                    history.return_value = pulls
                    self.assertEqual(awaiting(self.loop, self.project, earlier), waiting)

    def test_operator_and_ticket_base_conflicts_settle_together_across_restart(self):
        original = f"{self.base}^"
        self.clash()
        self.add_second_member()
        self.command("switch", "-c", "task/extra", self.command("rev-parse", f"{original}^{{commit}}"))
        head = self.commit_file("shared.txt", "operator edit\n")
        self.command("push", "origin", "task/extra")
        self.command("switch", BRANCH)
        pin = dict(repository=REPO, issue=None, kind="operator", pull=30, branch="task/extra", head=head,
                   base_branch="main", scope=["shared.txt"])
        self.assertTrue(self.store.adopt_pull(pin, disarm=False))
        with patch("fleet.loop.run.batch_admission.operator_problem", return_value=None):
            cut = self.reach("admitted")
            self.assertEqual({member["pull"] for member in cut["members"]}, {16, 17, 30})
            recut = self.step("reserved")
        self.assertEqual([member["issue"] for member in recut["members"]], [2])
        self.assertEqual(recut["receipts"]["operator_failures"], {"30": head})
        self.assertEqual({row["pull"]: row["against"] for row in recut["receipts"]["conflicts"]}, {16: "base", 30: "base"})
        self.assertEqual(self.ticket().state, "landing_retry")
        with open_project(self.project.database) as reopened:
            self.assertEqual(reopened.landing_batch(), recut)
            self.assertEqual(reopened.batch_pulls(REPO), [])
            self.assertTrue(reopened.finish_batch(recut))
            self.assertEqual(reopened.batch_pulls(REPO), [])
        self.assertEqual([row["head"] for row in landing_status(self.project.database)["returned"]], [head])
        self.assertTrue(self.store.adopt_pull(pin, disarm=False))
        self.assertNotIn("returned", landing_status(self.project.database))

    def test_any_moved_branch_stops_every_conflict_write(self):
        self.add_second_member("task.txt")
        batch = self.reach("admitted")
        before = self.ticket(), self.second()
        for number, branch in ((2, "task/b"), (1, BRANCH)):
            with self.subTest(branch=branch):
                self.assert_moved_branch_holds(batch, number, branch)
        self.assertEqual((self.ticket(), self.second()), before)

    def test_moved_unrelated_branch_stops_the_coder_round(self):
        self.clash()
        self.add_second_member()
        batch = self.reach("admitted")
        before = self.ticket(), self.second()
        self.assert_moved_branch_holds(batch, 2, "task/b")
        self.assertEqual((self.ticket(), self.second(), self.leases()), (*before, []))

    def assert_moved_branch_holds(self, batch, number, branch):
        ref, head = f"refs/heads/{branch}", self.remote_sha(branch)
        self.command("update-ref", ref, self.base, path=self.remote)
        held = self.step()
        self.assertEqual((held["generation"], held["stage"], held["receipts"]), (batch["generation"], "admitted", {}))
        self.assertEqual(held["blockers"], [f"#{number} head moved or is unavailable. Rebuild before routing its conflict."])
        self.command("update-ref", ref, head, path=self.remote)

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


class DirectorySplitTest(BatchRunCase):
    def review_push(self):
        self.command("switch", "main")
        (self.worktree / "a").mkdir()
        self.commit_file("a/one", "one\n")
        self.commit_file("a/two", "two\n")
        self.command("push", "origin", "main")
        self.command("switch", "-C", BRANCH)
        self.commit_file("task.txt", "reviewed task\n")
        self.reviewed = self.commit_file("a/new", "addition\n")
        self.command("push", "--force", "origin", BRANCH)
        self.command("switch", "main")
        for target, name in (("b", "one"), ("c", "two")):
            (self.worktree / target).mkdir()
            self.command("mv", f"a/{name}", f"{target}/{name}")
        self.command("commit", "-m", "Split directory evenly")
        self.base = self.command("rev-parse", "HEAD")
        self.command("push", "origin", "main")
        self.command("switch", BRANCH)
        super().review_push()

    def resolve_split(self):
        for _ in range(3):
            self.check()
        [coder] = self.leases()
        self.assertNotEqual(git(self.worktree, "merge", "--no-edit", self.base)[0], 0)
        self.command("mv", "a/new", "b/new")
        self.command("commit", "-m", "Resolve directory split")
        self.command("push", "origin", BRANCH)
        self.push(self.remote_sha(), owner=(coder.session.dispatch, coder.session.terminal))
        self.runs()
        self.check()

    def test_batch_resolution_without_paths_returns_to_ci_and_review(self):
        self.row["body"] = self.row["body"].replace("Owned paths: task.txt", "Owned paths: task.txt, a/**")
        self.reach("admitted")
        self.assertIsNone(self.step())
        self.assertIn("without naming paths", self.ticket().notes)
        self.resolve_split()
        self.assertEqual(self.ticket().state, "ci_pending")

    def test_serial_resolution_without_paths_still_stops(self):
        self.assertTrue(self.store.enter_landing(self.ticket(), "landing_retry", base=self.base,
                                                 notes=f"Merge base {self.base} into the task branch and resolve:"))
        self.resolve_split()
        self.assertEqual(self.ticket().state, "landing_check")
