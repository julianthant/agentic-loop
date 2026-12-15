import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from fleet.github.batch import Conflict, build_batch, contributors, proof_paths, publish_batch, remote_batch_head
from fleet.github.checkout import git
from fleet.github.client import GitHubError
from fleet.github.landing import LandingGit


class BatchTest(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.git("init", "-b", "main")
        self.git("config", "user.name", "Fleet Tests")
        self.git("config", "user.email", "fleet@localhost")
        self.start = self.commit("shared", "original")
        self.base = self.commit("shared", "base")

    def git(self, *args):
        code, output = git(self.root, *args)
        self.assertEqual(code, 0, output)
        return output

    def commit(self, path, value):
        (self.root / path).write_text(value + "\n")
        self.git("add", path)
        self.git("commit", "-m", value)
        return self.git("rev-parse", "HEAD")

    def member(self, path, value):
        self.git("switch", "--detach", self.start)
        return self.commit(path, value)

    def test_rebuild_uses_pins_in_order_and_preserves_dirty_coder_checkout(self):
        first = self.member("one", "first")
        second = self.member("two", "second")
        self.git("branch", "task/one", first)
        self.git("branch", "-f", "task/one", second)
        self.git("switch", "main")
        moved = self.commit("new", "later")
        (self.root / "shared").write_text("staged")
        self.git("add", "shared")
        (self.root / "shared").write_text("unstaged")
        (self.root / "scratch").write_text("private")
        before = self.git("status", "--porcelain")
        result = build_batch(self.root, self.base, [first, second])
        self.assertEqual(result.included, (first, second))
        self.assertEqual(result.conflicts, ())
        self.assertEqual(self.git("rev-parse", result.branch), result.head)
        self.assertEqual(self.git("show", "-s", "--format=%P", result.head + "^1"), f"{self.base} {first}")
        self.assertEqual(self.git("rev-parse", result.head + "^2"), second)
        self.assertEqual(self.git("ls-tree", "--name-only", result.head), "one\nshared\ntwo")
        self.assertEqual(self.git("show", result.head + ":shared"), "base")
        self.assertEqual(build_batch(self.root, self.base, [first, second]), result)
        self.assertEqual(self.git("status", "--porcelain"), before)
        self.assertEqual(self.git("symbolic-ref", "HEAD"), "refs/heads/main")
        self.assertEqual(self.git("rev-parse", "main"), moved)
        self.assertEqual(self.git("show", ":shared"), "staged")
        self.assertEqual((self.root / "shared").read_text(), "unstaged")
        self.assertEqual((self.root / "scratch").read_text(), "private")

    def test_conflicts_skip_entire_members_and_continue_from_last_clean_tree(self):
        first = self.member("one", "first")
        self.member("shared", "against base")
        base_conflict = self.commit("leak", "must be omitted")
        self.member("one", "against first")
        member_conflict = self.commit("other", "also omitted")
        last = self.member("two", "last")
        result = build_batch(self.root, self.base, [first, base_conflict, member_conflict, last])
        self.assertEqual(result.included, (first, last))
        self.assertEqual([(c.head, c.against, c.paths) for c in result.conflicts], [
            (base_conflict, "base", ("shared",)),
            (member_conflict, "member", ("one",)),
        ])
        self.assertEqual([c.earlier for c in result.conflicts], [(), ((first, ("one",)),)])
        self.assertEqual(self.git("ls-tree", "--name-only", result.head), "one\nshared\ntwo")
        self.assertEqual(self.git("show", result.head + ":one"), "first")
        self.assertEqual(self.git("show", result.head + ":shared"), "base")
        self.assertEqual(self.git("rev-parse", result.head + "^1^2"), first)
        self.assertEqual(self.git("rev-parse", result.head + "^2"), last)

    def test_empty_or_all_conflicting_batch_has_no_branch(self):
        conflict = self.member("shared", "against base")
        for members in ([], [conflict]):
            result = build_batch(self.root, self.base, members)
            self.assertIsNone(result.head)
            self.assertIsNone(result.branch)
            self.assertEqual(result.included, ())
            self.assertEqual(len(result.conflicts), len(members))
        self.assertEqual(self.git("for-each-ref", "refs/heads/landing/"), "")

    def test_missing_noncommit_and_unpinned_inputs_never_leave_a_partial_branch(self):
        first = self.member("one", "first")
        for invalid in ("f" * 40, "main", self.base[:10], self.git("rev-parse", "HEAD^{tree}")):
            for base, members in ((invalid, [first]), (self.base, [first, invalid])):
                with self.subTest(base=base, members=members), self.assertRaises(GitHubError):
                    build_batch(self.root, base, members)
        self.assertEqual(self.git("for-each-ref", "refs/heads/landing/"), "")

    def test_ambiguous_preview_or_wrong_commit_never_becomes_a_conflict_or_a_branch(self):
        member = self.member("one", "first")
        tree = self.git("rev-parse", "HEAD^{tree}")
        for command, reply in (("merge-tree", (1, tree + "\0\0")), ("merge-tree", (128, "failed")),
                               ("merge-tree", (0, tree + "\0unexpected\0")), ("commit-tree", (0, member))):
            def fail(path, *args, **kwargs):
                if command in args:
                    return reply
                return git(path, *args, **kwargs)

            with self.subTest(reply=reply), patch("fleet.github.batch.git", fail), self.assertRaises(GitHubError):
                build_batch(self.root, self.base, [member])
        self.assertEqual(self.git("for-each-ref", "refs/heads/landing/"), "")

    def test_moved_landing_ref_is_never_overwritten(self):
        member = self.member("one", "first")
        result = build_batch(self.root, self.base, [member])
        self.git("branch", "-f", result.branch, self.base)
        with self.assertRaises(GitHubError):
            build_batch(self.root, self.base, [member])
        self.assertEqual(self.git("rev-parse", result.branch), self.base)

    def test_inherited_git_variables_cannot_redirect_the_private_checkout(self):
        member = self.member("one", "first")
        with patch.dict(os.environ, GIT_INDEX_FILE=str(self.root / ".git/index"),
                        GIT_WORK_TREE=str(self.root), GIT_DIR=str(self.root / ".git")):
            result = build_batch(self.root, self.base, [member])
        self.assertEqual(result.included, (member,))
        self.assertEqual(self.git("rev-parse", "HEAD"), member)
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_conflict_exit_without_paths_has_no_publishable_tree(self):
        member = self.member("one", "first")
        tree = self.git("rev-parse", "HEAD^{tree}")

        def pathless(path, *args, **kwargs):
            if "merge-tree" in args:
                return 1, tree + "\0"
            return git(path, *args, **kwargs)

        with patch("fleet.github.batch.git", pathless):
            result = build_batch(self.root, self.base, [member])
        self.assertEqual(result.conflicts, (Conflict(member, "base", ()),))
        self.assertIsNone(result.head)
        self.assertIsNone(result.branch)

    def test_directory_split_skips_the_addition_and_keeps_the_next_clean_member(self):
        (self.root / "a").mkdir()
        self.commit("a/one", "one")
        self.start = self.commit("a/two", "two")
        for target, name in (("b", "one"), ("c", "two")):
            (self.root / target).mkdir()
            self.git("mv", f"a/{name}", f"{target}/{name}")
        self.git("commit", "-m", "Split directory evenly")
        split = self.git("rev-parse", "HEAD")
        addition = self.member("a/new", "omitted")
        good = self.member("good", "included")
        last = self.member("last", "also included")
        for against, base, first, earlier in (("base", split, good, ()), ("member", self.start, split, ((split, ()),))):
            with self.subTest(against=against):
                result = build_batch(self.root, base, [first, addition, last])
                self.assertEqual(result.conflicts, (Conflict(addition, against, (), earlier),))
                self.assertEqual(result.included, (first, last))
                self.assertEqual(self.git("rev-parse", result.head + "^2"), last)
                self.assertEqual(self.git("ls-tree", "-r", "--name-only", result.head, "a", "b", "c"),
                                 "b/one\nc/two")

    def test_conflict_that_needs_two_earlier_members_names_both(self):
        (self.root / "a").mkdir()
        self.commit("a/one", "one")
        self.start = self.commit("a/two", "two")
        moves = []
        for target, name in (("b", "one"), ("c", "two")):
            self.git("switch", "--detach", self.start)
            (self.root / target).mkdir(exist_ok=True)
            self.git("mv", f"a/{name}", f"{target}/{name}")
            self.git("commit", "-m", f"Move {name}")
            moves.append(self.git("rev-parse", "HEAD"))
        edit = self.member("x", "earlier")
        addition = self.member("a/new", "omitted")
        both = self.commit("x", "later")
        split = [(head, ()) for head in moves]
        for order, later, paths, earlier in (
                (moves, addition, (), split), ([edit, *moves], addition, (), split),
                ([moves[0], edit, moves[1]], both, ("x",), [split[0], (edit, ("x",)), split[1]])):
            with self.subTest(order=order, later=later):
                result = build_batch(self.root, self.start, [*order, later])
                self.assertEqual(result.included, tuple(order))
                self.assertEqual(result.conflicts, (Conflict(later, "member", paths, tuple(earlier)),))

    def test_overlapping_combined_conflicts_name_every_contributor(self):
        checks = []

        def conflicts(heads):
            checks.append(heads)
            return ("x",) if {"a", "b"} <= set(heads) or {"a", "c"} <= set(heads) else None

        self.assertEqual(contributors(("a", "b", "c", "d"), conflicts), {"a": ("x",), "b": ("x",), "c": ("x",)})
        self.assertEqual(len(checks), len(set(checks)))

    def test_contributor_behind_an_unmergeable_group_is_still_named(self):
        def conflicts(heads):
            if set(heads) == {"a", "c"}:
                return False
            return ("x",) if "a" in heads or "b" in heads else None

        self.assertEqual(contributors(("a", "b", "c"), conflicts), {"a": ("x",), "b": ("x",)})

    def test_checkout_normalization_preserves_the_committed_crlf_blob(self):
        (self.root / "legacy").write_bytes(b"original\r\n")
        self.git("add", "legacy")
        base = self.commit(".gitattributes", "legacy text eol=lf")
        member = self.commit("one", "first")
        result = build_batch(self.root, base, [member])
        self.assertEqual(result.included, (member,))
        self.assertEqual(self.git("rev-parse", result.head + ":legacy"), self.git("rev-parse", base + ":legacy"))
        self.assertEqual(self.git("rev-parse", result.head + "^{tree}"), self.git("rev-parse", member + "^{tree}"))

    def test_publish_creates_the_branch_and_refuses_an_existing_one(self):
        remote = self.enterContext(TemporaryDirectory())
        self.git("init", "--bare", remote)
        self.git("remote", "add", "origin", remote)
        branch = "landing/batch/1-a"
        self.assertIsNone(remote_batch_head(self.root, branch))
        publish_batch(self.root, branch, self.start)
        self.assertEqual(remote_batch_head(self.root, branch), self.start)
        self.assertIsNone(remote_batch_head(self.root, "1-a"))
        with self.assertRaises(GitHubError):
            publish_batch(self.root, branch, self.base)
        self.assertEqual(remote_batch_head(self.root, branch), self.start)
        self.git("remote", "set-url", "origin", remote + "/missing")
        with self.assertRaises(GitHubError):
            remote_batch_head(self.root, branch)

    def test_only_a_batch_resolution_accepts_a_conflict_without_paths(self):
        (self.root / "a").mkdir()
        self.commit("a/one", "one")
        self.start = self.commit("a/two", "two")
        for target, name in (("b", "one"), ("c", "two")):
            (self.root / target).mkdir()
            self.git("mv", f"a/{name}", f"{target}/{name}")
        self.git("commit", "-m", "Split directory evenly")
        split = self.git("rev-parse", "HEAD")
        reviewed = self.member("a/new", "addition")
        self.git("switch", "-c", "task/a")
        self.assertNotEqual(git(self.root, "merge", "--no-edit", split)[0], 0)
        (self.root / "b").mkdir(exist_ok=True)
        self.git("mv", "a/new", "b/new")
        self.git("commit", "-m", "Resolve directory split")
        landing = LandingGit(None, self.root, "task/a", "main")
        head = self.git("rev-parse", "HEAD")
        self.assertFalse(landing.equivalent(reviewed, split, head, [], pathless=True))
        with self.assertRaisesRegex(GitHubError, "could not preview the landing merge"):
            landing.equivalent(reviewed, split, head, [])

class ProofPathsTest(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        for args in (("init", "-b", "main"), ("config", "user.name", "Fleet Tests"), ("config", "user.email", "fleet@localhost")):
            self.git(*args)
        (self.root / "packages").mkdir()
        (self.root / "packages" / "core.py").write_text("core\n")
        (self.root / "notes.txt").write_text("notes\n")
        self.git("add", ".")
        self.git("commit", "-m", "base")
        self.base = self.git("rev-parse", "HEAD")

    def git(self, *args):
        code, output = git(self.root, *args)
        self.assertEqual(code, 0, output)
        return output

    def change(self, *args):
        self.git("switch", "--detach", self.base)
        self.git(*args)
        self.git("commit", "-m", " ".join(args))
        return self.git("rev-parse", "HEAD")

    def test_renames_deletes_and_edits_select_by_either_side_of_the_complete_diff(self):
        extras = {"package.yml": ["packages/**"], "docs.yml": ["docs/**"]}
        self.git("config", "diff.renames", "copies")
        for args in (("mv", "packages/core.py", "core.py"), ("rm", "packages/core.py")):
            with self.subTest(args=args):
                head = self.change(*args)
                changed, matches = proof_paths(self.root, self.base, head, extras)
                self.assertIn("packages/core.py", changed)
                self.assertEqual((bool(matches["package.yml"]), matches["docs.yml"]), (True, []))
        head = self.change("mv", "notes.txt", "packages/notes.txt")
        changed, matches = proof_paths(self.root, self.base, head, extras)
        self.assertEqual(sorted(changed), ["notes.txt", "packages/notes.txt"])
        self.assertEqual(matches["package.yml"], ["packages/notes.txt"])
        head = self.change("mv", "notes.txt", "other.txt")
        self.assertEqual(proof_paths(self.root, self.base, head, extras)[1], {"package.yml": [], "docs.yml": []})

    def test_a_changed_gitlink_selects_its_proof_even_when_the_repository_ignores_submodules(self):
        self.git("config", "diff.ignoreSubmodules", "all")
        self.git("update-index", "--add", "--cacheinfo", f"160000,{'1' * 40},packages/vendor")
        self.git("commit", "-m", "add gitlink")
        base = self.git("rev-parse", "HEAD")
        self.git("update-index", "--cacheinfo", f"160000,{'2' * 40},packages/vendor")
        (self.root / "notes.txt").write_text("edited\n")
        self.git("add", "notes.txt")
        self.git("commit", "-m", "move gitlink and edit notes")
        changed, matches = proof_paths(self.root, base, self.git("rev-parse", "HEAD"), {"package.yml": ["packages/**"]})
        self.assertEqual(sorted(changed), ["notes.txt", "packages/vendor"])
        self.assertEqual(matches, {"package.yml": ["packages/vendor"]})

    def test_unreadable_commits_fail_closed(self):
        with self.assertRaises(GitHubError):
            proof_paths(self.root, self.base, "f" * 40, {"package.yml": ["packages/**"]})
