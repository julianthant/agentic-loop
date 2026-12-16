from unittest.mock import patch

from fleet.cli.cleanup import other_owner
from fleet.finish.branches import restore
from fleet.github.client import GitHubError
from tests.cli.cleanup_support import ClosedBranchCase


class BranchProofTest(ClosedBranchCase):
    def setUp(self):
        super().setUp()
        self.origin = self.root.parent / "remote"

    def track(self, sha):
        self.command("update-ref", "refs/remotes/origin/main", sha)

    def record(self, head, *kinds):
        with self.store() as store:
            for kind in kinds:
                store.record_owned(15, kind, "mac" if kind == "local_branch" else "", self.branch, head=head)

    def kinds(self):
        return {row.kind for row in self.owned()}

    def test_bundles_a_recorded_local_branch_only_the_stale_base_contains(self):
        head = self.leave_branch(commits=1, remote=False)
        self.record(head, "local_branch")
        self.track(head)
        code, out, _ = self.cleanup()
        self.assertEqual(code, 0)
        self.assertIn(f"would bundle {self.branch} of #15", out)
        self.assertNotIn("would remove", out)
        present = []
        with self.before("push", lambda: present.append((self.bundle.is_file(), self.local()))):
            code, out, _ = self.cleanup("--act")
        self.assertEqual(code, 0, out)
        self.assertEqual(present, [(True, head)])
        self.assertIn(f"{head} refs/heads/{self.branch}", self.command("bundle", "list-heads", str(self.bundle)))
        self.assertEqual((self.local(), self.owned()), ("", []))

    def test_keeps_a_worktree_only_the_stale_base_contains(self):
        self.commit("Unique", at=self.path)
        self.listed()
        self.track(self.command("rev-parse", "HEAD", at=self.path))
        self.assert_kept("1 commit beyond origin/main")
        self.own()
        code, out, _ = self.cleanup("--act")
        self.assertEqual(code, 0)
        self.assertIn(f"#15 {self.branch}: unlanded (1 commit)", out)
        self.assertNotIn("worktree rm", self.orca.verbs())
        self.assertNotIn("terminal close", self.orca.verbs())

    def test_keeps_recorded_resources_when_the_current_base_cannot_be_read(self):
        self.own()
        before = self.owned()
        self.command("update-ref", "-d", "refs/heads/main", at=self.origin)
        code, out, _ = self.cleanup("--act")
        self.assertEqual(code, 1)
        self.assertIn("keep owned resources for #15: cannot confirm origin/main", out)
        self.assertEqual(self.owned(), before)
        self.assertNotIn("terminal close", self.orca.verbs())

    def fork_from_the_later_base(self):
        first = self.command("rev-parse", "main~1")
        self.command("merge", "--ff-only", "main", at=self.path)
        return first, self.leave_branch(commits=1)

    def rewind(self, sha):
        self.command("update-ref", "refs/heads/main", sha, at=self.origin)

    def test_never_reuses_a_bundle_whose_prerequisites_left_the_base(self):
        first, head = self.fork_from_the_later_base()
        self.command("config", "receive.denyDeletes", "true", at=self.origin)
        self.assertEqual(self.cleanup("--act")[0], 1)
        self.assertTrue(self.bundle.is_file())
        self.command("config", "receive.denyDeletes", "false", at=self.origin)
        self.rewind(first)
        code, out, _ = self.cleanup("--act")
        self.assertEqual(code, 0, out)
        self.assertIn("branch-2.bundle and deleted it (2 unique commits)", out)
        self.assert_restores("branch-2.bundle", head)

    def assert_restores(self, name, head):
        base = self.command("rev-parse", "main", at=self.origin)
        fresh = self.root.parent / "fresh"
        fresh.mkdir()
        self.command("init", "-b", "main", at=fresh)
        self.command("fetch", str(self.origin), "refs/heads/main", at=fresh)
        self.assertEqual(self.command("rev-parse", "FETCH_HEAD", at=fresh), base)
        self.command("fetch", str(self.bundle.with_name(name)),
                     f"refs/heads/{self.branch}:refs/heads/restored", at=fresh)
        self.assertEqual(self.command("rev-parse", "restored", at=fresh), head)

    def test_keeps_the_branch_when_the_base_rewinds_while_the_bundle_is_written(self):
        first, head = self.fork_from_the_later_base()
        with self.before("bundle", lambda: self.rewind(first)):
            code, out, _ = self.cleanup("--act")
        self.assertEqual(code, 1)
        self.assertIn("origin/main was rewound during cleanup", out)
        self.assertEqual((self.local(), self.remote()), (head, head))

    def publish(self):
        self.command("push", str(self.origin), f"{self.head}:refs/heads/{self.branch}")
        self.record(None, "remote_branch")

    def restore(self):
        self.command("update-ref", f"refs/heads/{self.branch}", self.head)
        self.record(None, "local_branch")

    def test_keeps_everything_when_the_other_head_appears_while_the_bundle_is_written(self):
        self.head = self.leave_branch(commits=1, remote=False)
        self.record(self.head, "local_branch")
        with self.before("bundle", self.publish):
            code, out, _ = self.cleanup("--act")
        self.assertEqual(code, 1)
        self.assertIn("the branch moved during cleanup", out)
        self.assertEqual((self.local(), self.remote()), (self.head, self.head))
        self.assertEqual(self.kinds(), {"local_branch", "remote_branch"})

    def test_keeps_the_row_of_a_remote_branch_that_appears_at_the_local_deletion(self):
        self.head = self.leave_branch(commits=1, remote=False)
        self.record(self.head, "local_branch")
        with self.before("push", self.publish):
            code, out, _ = self.cleanup("--act")
        self.assertEqual(code, 1)
        self.assertIn(f"keep branch {self.branch} of #15: it appeared on GitHub during cleanup", out)
        self.assertNotIn("deleted it", out)
        self.assertEqual((self.local(), self.remote()), ("", self.head))
        self.assertEqual(self.kinds(), {"remote_branch"})

    def test_keeps_the_row_of_a_local_branch_that_appears_at_the_remote_deletion(self):
        self.head = self.leave_branch(commits=1, local=False)
        self.record(None, "remote_branch")
        with self.before("push", self.restore, module="remote_branch"):
            code, out, _ = self.cleanup("--act")
        self.assertEqual(code, 1)
        self.assertIn(f"keep branch {self.branch} of #15: it appeared in the main checkout during cleanup", out)
        self.assertEqual((self.local(), self.remote()), (self.head, ""))
        self.assertEqual(self.kinds(), {"local_branch"})

    def test_never_reuses_a_bundle_with_a_truncated_pack(self):
        head = self.leave_branch(commits=1)
        self.command("config", "receive.denyDeletes", "true", at=self.origin)
        self.assertEqual(self.cleanup("--act")[0], 1)
        self.command("config", "receive.denyDeletes", "false", at=self.origin)
        data = self.bundle.read_bytes()
        self.bundle.write_bytes(data[:data.index(b"\n\n") + 22])
        self.command("bundle", "verify", str(self.bundle))
        code, out, _ = self.cleanup("--act")
        self.assertEqual(code, 0, out)
        self.assertIn("branch-2.bundle and deleted it (1 unique commit)", out)
        self.assertEqual((self.local(), self.remote()), ("", ""))
        self.assert_restores("branch-2.bundle", head)

    def protect(self, name):
        config = self.root / "fleet.toml"
        config.write_text(config.read_text().replace(f'{name} = "main"', f'{name} = "{self.branch}"'), encoding="utf-8")

    def test_every_pass_leaves_a_protected_branch_and_its_worktree(self):
        original = (self.root / "fleet.toml").read_text()
        for name in ("staging_branch", "production_branch"):
            with self.subTest(name=name):
                (self.root / "fleet.toml").write_text(original, encoding="utf-8")
                self.protect(name)
                for args in ((), ("--act",)):
                    self.assertEqual(self.cleanup(*args), (0, "", ""))
        self.assertNotIn("worktree rm", self.orca.verbs())
        head = self.leave_branch(remote=False)
        self.record(head, "local_branch")
        for args in ((), ("--act",)):
            self.assertEqual(self.cleanup(*args), (0, "", ""))
        self.assertEqual((self.local(), self.kinds()), (head, {"local_branch"}))

    def test_forgets_only_the_missing_remote_beside_an_unlanded_worktree(self):
        self.commit("Unique", at=self.path)
        self.listed()
        self.own()
        self.record(None, "remote_branch")
        head = self.local()
        code, out, _ = self.cleanup()
        self.assertEqual((code, self.kinds()), (0, {"terminal", "worktree", "local_branch", "remote_branch"}))
        self.assertIn(f"would forget remote_branch {self.branch} of #15", out)
        code, out, _ = self.cleanup("--act")
        self.assertEqual(code, 0, out)
        self.assertIn(f"#15 {self.branch}: unlanded (1 commit)", out)
        self.assertIn(f"forgot remote_branch {self.branch} of #15", out)
        self.assertEqual(self.kinds(), {"terminal", "worktree", "local_branch"})
        self.assertEqual(self.local(), head)
        self.assertTrue(self.path.is_dir())
        self.assertNotIn("worktree rm", self.orca.verbs())

    def rewinding(self, sha):
        def find(*args):
            self.rewind(sha)
            return other_owner(*args)

        return patch("fleet.cli.cleanup.other_owner", side_effect=find)

    def test_holds_a_recorded_branch_when_the_base_rewinds_during_the_owner_check(self):
        first, later = self.command("rev-parse", "main~1"), self.command("rev-parse", "main")
        self.command("merge", "--ff-only", "main", at=self.path)
        head = self.leave_branch(remote=False)
        with self.store() as store:
            store.record_owned(15, "terminal", "mac", "pane-one")
        self.record(head, "local_branch")
        before = self.owned()
        for args in ((), ("--act",)):
            self.rewind(later)
            with self.subTest(args=args), self.rewinding(first):
                code, out, _ = self.cleanup(*args)
                self.assertEqual(code, 1)
                self.assertEqual(out, f"keep branch {self.branch} of #15: origin/main was rewound during cleanup\n")
            self.assertEqual((self.local(), self.owned()), (head, before))
        self.assertNotIn("terminal close", self.orca.verbs())
        code, out, _ = self.cleanup("--act")
        self.assertEqual(code, 0, out)
        self.assertIn("and deleted it (1 unique commit)", out)
        self.assert_restores("branch.bundle", head)

    def test_holds_a_worktree_when_the_base_rewinds_during_the_owner_check(self):
        first, later = self.command("rev-parse", "main~1"), self.command("rev-parse", "main")
        self.command("merge", "--ff-only", "main", at=self.path)
        self.listed()
        for recorded in (False, True):
            if recorded:
                self.own()
            for args in ((), ("--act",)):
                self.rewind(later)
                with self.subTest(recorded=recorded, args=args), self.rewinding(first):
                    code, out, _ = self.cleanup(*args)
                    self.assertEqual(code, 1)
                    self.assertIn("origin/main was rewound during cleanup", out)
                    self.assertTrue(self.local() and self.path.is_dir())
        self.assertEqual(self.kinds(), {"terminal", "worktree", "local_branch"})
        self.assertNotIn("worktree rm", self.orca.verbs())
        self.assertNotIn("terminal close", self.orca.verbs())

    def test_keeps_the_missing_remote_row_while_another_open_ticket_claims_the_branch(self):
        self.commit("Unique", at=self.path)
        self.listed()
        self.own()
        self.record(None, "remote_branch")
        self.tracking.states[16] = "open"
        self.tracking.rows = {16: {"body": f"Branch: `{self.branch}`"}}
        self.assertNotIn("forgot", self.cleanup("--act")[1])
        self.assertIn("remote_branch", self.kinds())

    def test_a_bundle_restores_without_objects_from_the_source_repository(self):
        head = self.leave_branch(commits=1)
        base = self.command("rev-parse", "main")
        path = self.root.parent / "saved.bundle"
        ref = f"refs/heads/{self.branch}"
        self.command("bundle", "create", str(path), ref, f"^{base}")
        restore(self.root, path, base, {ref: head})
        with self.assertRaisesRegex(GitHubError, "does not restore"):
            restore(self.root, path, self.command("rev-parse", "main~1"), {ref: self.local("main")})
