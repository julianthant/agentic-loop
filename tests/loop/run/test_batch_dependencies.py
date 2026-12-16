from unittest.mock import patch

from fleet.github.checkout import git
from fleet.loop.run.batch_landing import advance
from fleet.store import open_project

from .support import REPO
from .test_batch_conflicts import BatchConflictCase
from .test_batch_landing import BatchLandingCase
from .test_rounds import BRANCH


class SharedDependencyTest(BatchConflictCase):
    def review_push(self):
        self.reviewed = self.commit_file("other.txt", "reviewed other\n")
        self.command("push", "origin", BRANCH)
        super().review_push()

    def test_member_waits_until_every_conflicting_earlier_member_lands(self):
        self.row["body"] = self.row["body"].replace("Owned paths: task.txt", "Owned paths: task.txt, other.txt")
        first = self.add_second_member("task.txt")
        with self.store._connection as db:
            db.execute("UPDATE tickets SET updated_at = 3 WHERE issue = 1")
        second = self.add_operator("other.txt", self.base)["head"]
        with patch("fleet.loop.run.batch_admission.operator_problem", return_value=None) as problem:
            cut = self.reach("admitted")
            self.assertEqual([member["pull"] for member in cut["members"]], [17, 30, 16])
            recut = self.step("reserved")
            [conflict] = recut["receipts"]["conflicts"]
            self.assertEqual(sorted(conflict["paths"]), ["other.txt", "task.txt"])
            self.assertEqual([(row["pull"], row["head"], row["paths"]) for row in conflict["earlier"]],
                             [(17, first, ["task.txt"]), (30, second, ["other.txt"])])
            self.assertTrue(self.store.finish_batch(recut))
            problem.return_value = "not ready"
            batch = self.reach("built")
            self.assertEqual([member["pull"] for member in batch["members"]], [17])
            self.land(batch)
            with open_project(self.project.database) as reopened:
                advance(self.loop, self.project)
                self.assertIsNone(reopened.landing_batch())
            problem.return_value = None
            batch = self.reach("built")
            self.assertEqual([member["pull"] for member in batch["members"]], [30])
            self.land(batch)
            rebuilt = self.step("reserved")
        self.assertEqual(([member["pull"] for member in rebuilt["members"]], rebuilt["base"]), ([16], self.base))


class CombinedDependencyTest(BatchConflictCase):
    def review_push(self):
        self.command("switch", "main")
        (self.worktree / "a").mkdir()
        self.commit_file("a/one", "one\n")
        self.base = self.commit_file("a/two", "two\n")
        self.command("push", "origin", "main")
        self.command("switch", "-C", BRANCH)
        self.commit_file("task.txt", "reviewed task\n")
        self.reviewed = self.commit_file("a/new", "addition\n")
        self.command("push", "--force", "origin", BRANCH)
        super().review_push()

    def add_pull(self, number, change):
        branch = f"task/extra-{number}"
        self.command("switch", "-c", branch, self.base)
        change()
        head = self.command("rev-parse", "HEAD")
        self.command("push", "origin", branch)
        self.command("switch", BRANCH)
        self.assertTrue(self.store.adopt_pull(dict(
            repository=REPO, issue=None, kind="operator", pull=number, branch=branch, head=head,
            base_branch="main", scope=["**"]), disarm=False))

    def move(self, name, target):
        (self.worktree / target).mkdir()
        self.command("mv", f"a/{name}", f"{target}/{name}")
        self.command("commit", "-m", f"Move {name}")

    def defer(self, edited):
        self.row["body"] = self.row["body"].replace("Owned paths: task.txt", "Owned paths: task.txt, a/**")
        self.add_pull(31, lambda: self.move("one", "b"))
        self.add_pull(32, lambda: self.move("two", "c"))
        self.add_pull(33, lambda: self.commit_file(edited, "operator edit\n"))
        with self.store._connection as db:
            db.execute("UPDATE batch_pulls SET ready_at = pull")
            db.execute("UPDATE tickets SET updated_at = 40 WHERE issue = 1")
        self.ready = {31, 32, 33}
        self.enterContext(patch("fleet.loop.run.batch_admission.operator_problem",
                                side_effect=lambda *args: None if args[-1]["pull"] in self.ready else "not ready"))
        self.assertEqual([member["pull"] for member in self.reach("admitted")["members"]], [31, 32, 33, 16])
        recut = self.step("reserved")
        self.assertTrue(self.store.finish_batch(recut))
        [conflict] = recut["receipts"]["conflicts"]
        return {row["pull"]: row["paths"] for row in conflict["earlier"]}

    def land_ready(self, *pulls):
        self.ready = set(pulls)
        batch = self.reach("built")
        self.assertEqual([member["pull"] for member in batch["members"]], list(pulls))
        self.land(batch)
        self.ready = set()

    def test_landing_the_named_edit_alone_keeps_the_combined_dependency(self):
        self.assertEqual(self.defer("task.txt"), {31: [], 32: [], 33: ["task.txt"]})
        self.land_ready(33)
        with open_project(self.project.database) as reopened:
            advance(self.loop, self.project)
            self.assertIsNone(reopened.landing_batch())
        self.assertEqual(self.ticket().state, "push")
        self.land_ready(31, 32)
        self.assertEqual([member["pull"] for member in self.step("reserved")["members"]], [16])

    def test_unrelated_edit_is_not_a_prerequisite(self):
        self.assertEqual(self.defer("unrelated.txt"), {31: [], 32: []})
        self.land_ready(31, 32)
        with open_project(self.project.database) as reopened:
            advance(self.loop, self.project)
            self.assertEqual([member["pull"] for member in reopened.landing_batch()["members"]], [16])


class DirectorySplitTest(BatchLandingCase):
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

    def serial_conflict(self):
        self.assertTrue(self.store.enter_landing(self.ticket(), "landing_retry", base=self.base,
                                                 notes=f"Merge base {self.base} into the task branch and resolve:"))

    def test_serial_resolution_without_paths_stops_beside_another_tickets_receipt(self):
        batch = self.store.start_batch(REPO, self.base, [{"issue": 9, "pull": 99, "head": self.reviewed}], "old")
        receipt = dict(issue=9, pull=99, head=self.reviewed, base=self.base, against="base", paths=[], earlier=[])
        self.assertTrue(self.store.finish_batch(self.store.update_batch(batch, receipts={"conflicts": [receipt]})))
        self.serial_conflict()
        self.resolve_split()
        self.assertEqual(self.ticket().state, "landing_check")

    def test_serial_retry_after_a_batch_return_still_stops(self):
        self.row["body"] = self.row["body"].replace("Owned paths: task.txt", "Owned paths: task.txt, a/**")
        self.reach("admitted")
        self.assertIsNone(self.step())
        self.assertTrue(self.store.batch_returned(self.ticket()))
        self.serial_conflict()
        self.assertFalse(self.store.batch_returned(self.ticket()))
        self.resolve_split()
        self.assertEqual(self.ticket().state, "landing_check")
