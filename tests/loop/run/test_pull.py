import os
import tempfile
import unittest
from unittest import mock
from pathlib import Path

from fleet.github.checkout import PINNED, PullResult, _credentials, fast_forward, git
from fleet.loop.run import Loop
from fleet.store import DecisionsStore

from .support import MACHINE, LoopCase, quiet_pull


class Git:
    """Answers git calls from a table keyed by the first argument and records every call."""

    def __init__(self, **answers):
        self.head = "main"
        self.answers = {"toplevel": (0, "/p"), "status": (0, ""), "fetch": (0, ""), "merge-base": (0, ""),
                        "merge": (0, "Updating a..b"), **answers}
        self.calls = []

    def __call__(self, path, *args):
        self.calls.append(args)
        verb = next(arg for arg, before in zip(args, ("",) + args) if before != "-c" and arg != "-c")
        if verb == "rev-parse":
            return self.answers["toplevel"]
        if verb == "symbolic-ref":
            return (0, f"refs/heads/{self.head}")
        return self.answers[verb]

    def verbs(self):
        return [next(arg for arg, before in zip(call, ("",) + call) if before != "-c" and arg != "-c")
                for call in self.calls]


def commit(path, *args):
    """Commits in a test repository through the checkout's own git runner."""
    code, out = git(path, "-c", "user.name=test", "-c", "user.email=test", "-c", "commit.gpgsign=false",
                    "commit", "-q", *args)
    assert code == 0, out


class FastForwardTest(unittest.TestCase):
    def test_a_clean_checkout_on_the_base_fetches_and_fast_forwards(self):
        git = Git()
        self.assertEqual(fast_forward("/p", "main", git).state, "fast-forwarded")
        self.assertEqual(git.calls[-1], (*PINNED, "-c", "branch.main.mergeOptions=", "merge", "--ff-only", "--no-squash",
                                         "--no-autostash", "--no-overwrite-ignore", "--strategy=ort",
                                         "refs/remotes/origin/main"))
        self.assertIn((*PINNED, "fetch", "--refmap=", "--no-tags", "--no-recurse-submodules", "origin",
                       "+refs/heads/main:refs/remotes/origin/main"), git.calls)
        self.assertIn(("status", "--porcelain", "--untracked-files=no", "--ignore-submodules=none"), git.calls)

    def test_a_branch_switch_during_the_fetch_stops_the_merge(self):
        git = Git()

        def switching(path, *args):
            if args[0] == "status" and "fetch" in git.verbs():
                git.head = "task/x"  # the switch lands while the post-fetch scan runs
            return git(path, *args)
        self.assertEqual(fast_forward("/p", "main", switching).state, "skipped: on task/x, not main")
        self.assertIn("fetch", git.verbs())
        self.assertNotIn("merge", git.verbs())

    def test_an_edit_made_during_the_fetch_stops_the_merge(self):
        git = Git()
        states = iter([(0, ""), (0, " M file.txt")])

        def editing(path, *args):
            if args[0] == "status":
                git.calls.append(args)
                return next(states)
            return git(path, *args)
        self.assertEqual(fast_forward("/p", "main", editing).state, "skipped: local changes")
        self.assertNotIn("merge", git.verbs())

    def test_a_folder_inside_another_checkout_is_skipped_without_fetching(self):
        git = Git(toplevel=(0, "/parent"))
        self.assertEqual(fast_forward("/parent/p", "main", git).state, "skipped: /parent/p is inside the checkout at /parent")
        self.assertNotIn("fetch", git.verbs())

    def test_a_real_ignored_folder_inside_a_clean_parent_checkout_is_left_alone(self):
        with tempfile.TemporaryDirectory() as folder:
            parent = Path(folder)
            self.assertEqual(git(parent, "init", "-q", "-b", "main")[0], 0)
            (parent / ".gitignore").write_text("project/\n")
            git(parent, "add", ".gitignore")
            commit(parent, "-m", "ignore project")
            (parent / "project").mkdir()
            self.assertTrue(fast_forward(parent / "project", "main").state.startswith("skipped:"))

    def test_a_real_ignored_file_the_update_would_overwrite_is_kept(self):
        with tempfile.TemporaryDirectory() as folder:
            origin, local = Path(folder, "origin"), Path(folder, "local")
            origin.mkdir()
            self.assertEqual(git(origin, "init", "-q", "-b", "main")[0], 0)
            (origin / ".gitignore").write_text("build.out\n")
            git(origin, "add", ".gitignore")
            commit(origin, "-m", "ignore build.out")
            self.assertEqual(git(folder, "clone", "-q", str(origin), str(local))[0], 0)
            (origin / "build.out").write_text("tracked upstream\n")
            git(origin, "add", "-f", "build.out")
            commit(origin, "-m", "track build.out")
            (local / "build.out").write_text("local only\n")
            head = git(local, "rev-parse", "HEAD")[1]
            self.assertTrue(fast_forward(local, "main").state.startswith("failed: merge --ff-only"))
            self.assertEqual((local / "build.out").read_text(), "local only\n")
            self.assertEqual(git(local, "rev-parse", "HEAD")[1], head)

    def test_a_real_fetch_mapping_that_leaves_out_the_base_still_fast_forwards(self):
        with tempfile.TemporaryDirectory() as folder:
            origin, local = Path(folder, "origin"), Path(folder, "local")
            origin.mkdir()
            self.assertEqual(git(origin, "init", "-q", "-b", "main")[0], 0)
            commit(origin, "--allow-empty", "-m", "first")
            self.assertEqual(git(folder, "clone", "-q", str(origin), str(local))[0], 0)
            git(local, "config", "remote.origin.fetch", "+refs/heads/other:refs/remotes/origin/other")
            commit(origin, "--allow-empty", "-m", "second")
            self.assertEqual(fast_forward(local, "main").state, "fast-forwarded")
            self.assertEqual(git(local, "rev-parse", "HEAD")[1], git(origin, "rev-parse", "HEAD")[1])

    def clone_behind(self, folder):
        """An origin one commit ahead of its clone; returns both."""
        origin, local = Path(folder, "origin"), Path(folder, "local")
        origin.mkdir()
        self.assertEqual(git(origin, "init", "-q", "-b", "main")[0], 0)
        commit(origin, "--allow-empty", "-m", "first")
        self.assertEqual(git(folder, "clone", "-q", str(origin), str(local))[0], 0)
        (origin / "new.txt").write_text("upstream\n")
        git(origin, "add", "new.txt")
        commit(origin, "-m", "second")
        return origin, local

    def test_a_real_checkout_with_an_untracked_file_fast_forwards(self):
        with tempfile.TemporaryDirectory() as folder:
            origin, local = self.clone_behind(folder)
            untracked = local / "local.txt"
            untracked.write_text("local only\n")
            self.assertEqual(fast_forward(local, "main").state, "fast-forwarded")
            self.assertEqual(git(local, "rev-parse", "HEAD")[1], git(origin, "rev-parse", "HEAD")[1])
            self.assertEqual(untracked.read_text(), "local only\n")

    def test_a_real_untracked_file_the_update_would_overwrite_is_kept(self):
        with tempfile.TemporaryDirectory() as folder:
            origin, local = self.clone_behind(folder)
            untracked = local / "new.txt"
            untracked.write_text("local only\n")
            head = git(local, "rev-parse", "HEAD")[1]
            result = fast_forward(local, "main")
            self.assertTrue(result.state.startswith("failed: merge --ff-only"))
            self.assertIn("new.txt", result.state)
            self.assertIn("would be overwritten", result.state)
            self.assertTrue(result.behind)
            commit(origin, "--allow-empty", "-m", "third")
            self.assertEqual(fast_forward(local, "main"), result)
            self.assertEqual(untracked.read_text(), "local only\n")
            self.assertEqual(git(local, "rev-parse", "HEAD")[1], head)

    def test_a_real_tracked_edit_reports_a_behind_base_without_merging(self):
        with tempfile.TemporaryDirectory() as folder:
            _, local = self.clone_behind(folder)
            local_edit = local / "local.txt"
            local_edit.write_text("staged edit\n")
            self.assertEqual(git(local, "add", "local.txt")[0], 0)
            head = git(local, "rev-parse", "HEAD")[1]
            self.assertEqual(fast_forward(local, "main"), PullResult("skipped: local changes", behind=True))
            self.assertEqual(git(local, "rev-parse", "HEAD")[1], head)
            self.assertEqual(git(local, "status", "--porcelain")[1], "A  local.txt")

    def test_a_real_off_base_checkout_reports_that_its_base_is_behind(self):
        with tempfile.TemporaryDirectory() as folder:
            _, local = self.clone_behind(folder)
            self.assertEqual(git(local, "switch", "-c", "task/x")[0], 0)
            head = git(local, "rev-parse", "HEAD")[1]
            self.assertEqual(fast_forward(local, "main"), PullResult("skipped: on task/x, not main", behind=True))
            self.assertEqual(git(local, "symbolic-ref", "--short", "HEAD")[1], "task/x")
            self.assertEqual(git(local, "rev-parse", "refs/heads/main")[1], head)

    def test_a_real_fetch_mapping_onto_a_local_branch_leaves_that_branch_alone(self):
        with tempfile.TemporaryDirectory() as folder:
            origin, local = self.clone_behind(folder)
            git(local, "branch", "saved-work")
            commit(local, "--allow-empty", "-m", "unpushed")  # main moves on, so saved-work diverges from origin
            git(local, "branch", "-f", "saved-work", "HEAD")
            git(local, "reset", "-q", "--hard", "HEAD~1")
            saved = git(local, "rev-parse", "saved-work")[1]
            git(local, "config", "--add", "remote.origin.fetch", "+refs/heads/main:refs/heads/saved-work")
            self.assertEqual(fast_forward(local, "main").state, "fast-forwarded")
            self.assertEqual(git(local, "rev-parse", "saved-work")[1], saved)
            self.assertEqual(git(local, "rev-parse", "HEAD")[1], git(origin, "rev-parse", "HEAD")[1])

    def test_a_real_checkout_under_hostile_config_fast_forwards_and_touches_nothing_else(self):
        with tempfile.TemporaryDirectory() as folder:
            origin, local = self.clone_behind(folder)
            hooks = Path(folder, "hooks")
            hooks.mkdir()
            for hook in ("reference-transaction", "post-merge", "pre-merge-commit"):
                (hooks / hook).write_text("#!/bin/sh\nexit 1\n")
                (hooks / hook).chmod(0o755)
            hostile = Path(folder, "global.gitconfig")
            hostile.write_text(f"[core]\n\thooksPath = {hooks}\n[merge]\n\tff = false\n[pull]\n\ttwohead = ours\n"
                               "[status]\n\tshowUntrackedFiles = no\n"
                               f"[url \"{Path(folder, 'missing')}\"]\n\tinsteadOf = {origin}\n"
                               '[credential]\n\thelper = "!f() {\\n echo; }; f"\n')
            commit(local, "--allow-empty", "-m", "unpushed")
            git(local, "branch", "saved-work", "HEAD")
            git(local, "reset", "-q", "--hard", "HEAD~1")
            git(local, "tag", "main", "HEAD")  # a tag named like the base branch
            for key, value in (("remote.origin.fetch", "+refs/heads/main:refs/heads/saved-work"),
                               ("branch.main.mergeOptions", "--squash -s ours"), ("core.hooksPath", str(hooks))):
                git(local, "config", "--add", key, value)
            saved = git(local, "rev-parse", "refs/heads/saved-work")[1]
            with mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(hostile)}):
                self.assertEqual(fast_forward(local, "main").state, "fast-forwarded")
                pairs = _credentials()
            self.assertEqual(pairs[::2], ["-c"] * (len(pairs) // 2))
            self.assertTrue(all(value.startswith("credential.") for value in pairs[1::2]))
            self.assertIn("credential.helper=!f() {\n echo; }; f", pairs)
            self.assertEqual(git(local, "rev-parse", "refs/heads/main")[1], git(origin, "rev-parse", "HEAD")[1])
            self.assertEqual(git(local, "rev-parse", "refs/heads/saved-work")[1], saved)
            self.assertEqual(git(local, "status", "--porcelain")[1], "")

    def test_a_real_squash_merge_setting_still_fast_forwards(self):
        with tempfile.TemporaryDirectory() as folder:
            origin, local = self.clone_behind(folder)
            git(local, "config", "branch.main.mergeOptions", "--squash")
            self.assertEqual(fast_forward(local, "main").state, "fast-forwarded")
            self.assertEqual(git(local, "rev-parse", "HEAD")[1], git(origin, "rev-parse", "HEAD")[1])
            self.assertEqual(git(local, "status", "--porcelain")[1], "")

    def test_a_real_ours_strategy_setting_leaves_a_diverged_checkout_alone(self):
        with tempfile.TemporaryDirectory() as folder:
            _, local = self.clone_behind(folder)
            git(local, "config", "branch.main.mergeOptions", "-s ours")
            git(local, "config", "pull.twohead", "ours")
            commit(local, "--allow-empty", "-m", "local only")
            head = git(local, "rev-parse", "HEAD")[1]
            self.assertTrue(fast_forward(local, "main").state.startswith("failed: merge --ff-only"))
            self.assertEqual(git(local, "rev-parse", "HEAD")[1], head)
            self.assertEqual(git(local, "status", "--porcelain")[1], "")

    def test_a_real_tag_named_like_the_base_does_not_skip_it(self):
        with tempfile.TemporaryDirectory() as folder:
            self.assertEqual(git(folder, "init", "-q", "-b", "v1")[0], 0)
            commit(folder, "--allow-empty", "-m", "first")
            git(folder, "tag", "v1")
            self.assertTrue(fast_forward(Path(folder), "v1").state.startswith("failed: fetch"))

    def test_a_detached_head_is_skipped(self):
        git = Git()
        self.assertEqual(fast_forward("/p", "main", lambda path, *args: (1, "") if args[0] == "symbolic-ref"
                                      else git(path, *args)).state, "skipped: on a detached HEAD, not main")
        self.assertNotIn("merge", git.verbs())

    def test_a_real_dirty_submodule_hidden_by_its_ignore_setting_is_skipped(self):
        with tempfile.TemporaryDirectory() as folder:
            sub, local = Path(folder, "sub"), Path(folder, "local")
            for repo in (sub, local):
                repo.mkdir()
                self.assertEqual(git(repo, "init", "-q", "-b", "main")[0], 0)
            (sub / "file.txt").write_text("committed\n")
            git(sub, "add", "file.txt")
            commit(sub, "-m", "sub")
            code, out = git(local, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(sub), "mod")
            self.assertEqual(code, 0, out)
            git(local, "config", "-f", ".gitmodules", "submodule.mod.ignore", "dirty")
            git(local, "add", ".gitmodules")
            commit(local, "-m", "add mod")
            (local / "mod" / "file.txt").write_text("edited\n")
            self.assertEqual(fast_forward(local, "main").state, "skipped: local changes")

    def test_up_to_date_is_reported_as_such(self):
        self.assertEqual(fast_forward("/p", "main", Git(merge=(0, "Already up to date."))).state, "up to date")

    def test_another_branch_is_skipped_without_merging(self):
        git = Git()
        git.head = "task/x"
        self.assertEqual(fast_forward("/p", "main", git).state, "skipped: on task/x, not main")
        self.assertNotIn("merge", git.verbs())

    def test_local_changes_are_skipped_without_merging(self):
        git = Git(status=(0, " M file.py"))
        self.assertEqual(fast_forward("/p", "main", git).state, "skipped: local changes")
        self.assertNotIn("merge", git.verbs())

    def test_a_diverged_branch_fails_and_is_left_alone(self):
        state = fast_forward("/p", "main", Git(merge=(128, "fatal: Not possible to fast-forward"))).state
        self.assertTrue(state.startswith("failed: merge --ff-only"))

    def test_a_failed_fetch_is_reported(self):
        self.assertTrue(fast_forward("/p", "main", Git(fetch=(1, "no network"))).state.startswith("failed: fetch"))

    def test_a_real_missing_directory_is_skipped_not_raised(self):
        with tempfile.TemporaryDirectory() as folder:
            self.assertTrue(fast_forward(Path(folder), "main").state.startswith("skipped: not a git checkout"))


class LoopPullTest(LoopCase):
    def loop_with(self, pull):
        return Loop([self.project], self.tracking, self.orcas, self.accounts, MACHINE, run="run_fleet",
                    clock=self.clock, jobs=self.jobs, log=self.logs.append, read_usage=self.read_usage, pull=pull)

    def pulls(self, loop):
        loop.check()
        self.jobs.wait(5)
        return [action for action in loop.check()["actions"] if action["kind"] == "pull"]

    def test_each_check_pulls_the_main_checkout_with_the_base_branch(self):
        calls = []
        loop = self.loop_with(lambda path, branch: calls.append((path, branch)) or PullResult("up to date"))
        loop.check()
        self.jobs.wait(5)
        self.assertEqual(calls, [(self.project.root, "main")])

    def test_a_skip_is_recorded_in_the_actions(self):
        [action] = self.pulls(self.loop_with(lambda *_: PullResult("skipped: local changes")))
        self.assertEqual((action["repository"], action["state"]), (self.project.repository, "skipped: local changes"))

    def test_a_pull_that_raises_does_not_stop_the_check(self):
        def pull(*_):
            raise RuntimeError("boom")
        result = self.loop_with(pull).check()
        self.jobs.wait(5)
        self.assertEqual([action for action in result["actions"] if action["kind"] == "start"][0]["state"], "started")

    def test_a_pull_that_worked_adds_no_action(self):
        self.assertEqual(self.pulls(self.loop_with(quiet_pull)), [])

    def test_a_repeated_blocker_while_behind_opens_one_decision_until_success(self):
        blocked = PullResult("skipped: local changes", behind=True)
        outcomes = iter([blocked, PullResult("failed: fetch: offline", behind=True),
                         blocked, blocked, blocked, PullResult("fast-forwarded")])
        loop = self.loop_with(lambda *_: next(outcomes))
        decisions = DecisionsStore(self.accounts.path)
        for _ in range(3):
            loop.check()
            self.jobs.wait(5)
            self.assertEqual(decisions.list_decisions(), [])
        loop.check()
        self.jobs.wait(5)
        [decision] = decisions.list_decisions()
        self.assertEqual((decision.kind, decision.sender, decision.body),
                         ("pull", self.project.repository, blocked.state))
        decisions.mark_forwarded(decision.message_id, "forwarded-pull")
        self.assertFalse(decisions.record_answer("forwarded-pull", "Investigating"))
        loop.check()
        self.jobs.wait(5)
        self.assertEqual([row.message_id for row in decisions.list_decisions()], [decision.message_id])
        loop.check()
        self.jobs.wait(5)
        self.assertEqual(decisions.list_decisions(), [])

    def test_a_repeated_blocker_when_current_does_not_open_a_decision(self):
        loop = self.loop_with(lambda *_: PullResult("skipped: local changes"))
        for _ in range(3):
            loop.check()
            self.jobs.wait(5)
        self.assertEqual(DecisionsStore(self.accounts.path).list_decisions(), [])

    def test_a_skip_a_check_has_not_reported_survives_a_later_success(self):
        outcomes = iter(map(PullResult, ["skipped: local changes", "fast-forwarded"]))
        loop = self.loop_with(lambda *_: next(outcomes))
        loop.check()
        self.jobs.wait(5)
        loop.check()  # reports the skip and starts the second pull
        self.jobs.wait(5)
        [action] = [a for a in loop.check()["actions"] if a["kind"] == "pull"] or [None]
        self.assertIsNone(action)  # the skip was reported by the second check, not lost and not repeated

    def test_a_skip_is_reported_by_the_check_after_it_finishes_even_when_a_success_follows(self):
        outcomes = iter(map(PullResult, ["skipped: local changes", "fast-forwarded"]))
        loop = self.loop_with(lambda *_: next(outcomes))
        loop.check()
        self.jobs.wait(5)
        reported = [a["state"] for a in loop.check()["actions"] if a["kind"] == "pull"]
        self.assertEqual(reported, ["skipped: local changes"])

    def test_a_skip_whose_check_fails_to_save_is_reported_once_by_the_next_saved_check(self):
        outcomes = iter(map(PullResult, ["skipped: local changes", "failed: fetch: no network", "up to date", "up to date"]))
        loop = self.loop_with(lambda *_: next(outcomes))
        save, saves = self.accounts.record_check, []

        def flaky(name, result):
            if name == "loop":
                saves.append(result)
            if name == "loop" and len(saves) == 2:  # the check that would publish the skip
                self.jobs.wait(5)  # the next pull's outcome arrives during the failed save
                raise OSError("disk full")
            return save(name, result)
        self.accounts.record_check = flaky
        loop.check()
        self.jobs.wait(5)
        with self.assertRaises(OSError):
            loop.check()
        reported = [a["state"] for a in loop.check()["actions"] if a["kind"] == "pull"]
        self.assertEqual(reported, ["skipped: local changes", "failed: fetch: no network"])
        self.jobs.wait(5)
        self.assertEqual([a for a in loop.check()["actions"] if a["kind"] == "pull"], [])
