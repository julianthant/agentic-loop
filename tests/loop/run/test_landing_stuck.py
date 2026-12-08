from types import SimpleNamespace
from unittest.mock import patch

from .test_landing import LandingCase
from .test_rounds import run


class StuckRoundTest(LandingCase):
    def finder_files(self):
        (self.worktree / "web").mkdir()
        for path in (self.worktree / ".DS_Store", self.worktree / "web" / ".DS_Store"):
            path.write_bytes(b"finder")

    def test_push_with_untracked_finder_files_lands_a_draft_of_unknown_mergeability(self):
        self.draft("UNKNOWN")
        self.review_push()
        self.finder_files()
        self.check()
        self.assertEqual(self.ticket().state, "landing")
        self.finder_files_again()
        self.check()
        merged_head = self.remote_sha()
        self.command("merge-base", "--is-ancestor", self.base, merged_head)
        self.runs(run(merged_head, conclusion="success", number=102))
        self.finder_files_again()
        result = SimpleNamespace(returncode=0, stdout=b"[]", stderr=b"")
        with patch("fleet.github.landing.gh", return_value=result) as gh:
            self.check()
        self.assertEqual([call.args[0][1] for call in gh.call_args_list], ["checks", "ready", "merge"])
        self.assertEqual((self.leases(), self.coders()), ([], []))

    def finder_files_again(self):
        (self.worktree / "web").mkdir(exist_ok=True)
        (self.worktree / "web" / ".DS_Store").write_bytes(b"finder")

    def test_ci_pending_conflict_without_a_task_run_starts_a_conflict_coder(self):
        self.conflict()
        self.draft("DIRTY")
        self.push(self.reviewed)
        self.runs()
        self.check()
        self.assertEqual(self.ticket().state, "ci_failed")
        self.check()
        [coder] = self.coders()
        self.assertIn(f"Merge base {self.base}", coder["brief"])
        self.assertIn("shared.txt", coder["brief"])
        self.assertEqual(self.remote_sha(), self.reviewed)

    def test_ci_pending_without_a_conflict_keeps_waiting_for_its_task_run(self):
        self.push(self.reviewed)
        self.runs()
        self.check()
        self.check()
        self.assertEqual((self.ticket().state, self.coders()), ("ci_pending", []))
