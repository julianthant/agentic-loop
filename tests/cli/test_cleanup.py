import io
import unittest
from unittest.mock import patch

from tests.cli.test_finish import HEAD, FakeOrcaCli, FakeTracking, checkout, invoke, pull, worktree


class CleanupCommandTest(unittest.TestCase):
    def cleanup(self, tracking, orca, *args):
        return invoke("cleanup", tracking, orca, *args)

    def test_lists_a_merged_ticket_worktree_without_removing_it(self):
        orca = FakeOrcaCli(checkout() + [worktree("/checkouts/project-wt/live", "task/live", "d" * 40)])
        code, out, _ = self.cleanup(FakeTracking(pull()), orca)
        self.assertEqual(code, 0)
        self.assertEqual(out, "would remove /checkouts/project-wt/finish and branch task/cli/finish\n")
        self.assertEqual(orca.verbs(), ["worktree list"])

    def test_act_removes_the_worktree_and_its_branch_and_a_rerun_finds_nothing(self):
        orca = FakeOrcaCli(checkout())
        code, out, _ = self.cleanup(FakeTracking(pull()), orca, "--act")
        self.assertEqual(code, 0)
        self.assertIn("removed /checkouts/project-wt/finish", out)
        self.assertEqual(orca.calls[-1][1:6], ["worktree", "rm", "--worktree", "path:/checkouts/project-wt/finish",
                                               "--delete-branch"])
        self.assertEqual(self.cleanup(FakeTracking(pull()), orca, "--act")[:2], (0, ""))

    def test_a_head_published_on_the_branch_counts_as_proven(self):
        tracking = FakeTracking(pull(sha="c" * 40), heads={"task/cli/finish": HEAD})
        code, out, _ = self.cleanup(tracking, FakeOrcaCli(checkout()))
        self.assertEqual(code, 0)
        self.assertIn("would remove", out)

    def test_an_unpublished_branch_head_is_kept_and_reported(self):
        orca = FakeOrcaCli(checkout())
        code, out, _ = self.cleanup(FakeTracking(pull(sha="c" * 40)), orca, "--act")
        self.assertEqual(code, 1)
        self.assertIn("keep /checkouts/project-wt/finish: head aaaaaaa of task/cli/finish is not on GitHub", out)
        self.assertNotIn("worktree rm", orca.verbs())

    def test_a_refused_removal_keeps_the_worktree_and_reports_why(self):
        orca = FakeOrcaCli(checkout(), refuse_rm="contains modified or untracked files")
        code, out, _ = self.cleanup(FakeTracking(pull()), orca, "--act")
        self.assertEqual(code, 1)
        self.assertIn("contains modified or untracked files", out)

    def test_after_waits_for_the_terminal_to_be_released(self):
        orca = FakeOrcaCli(checkout(), terminal_open=2)
        with patch("fleet.cli.cleanup.sleep"):
            code, _, _ = self.cleanup(FakeTracking(pull()), orca, "--act", "--after", "pane-one")
        self.assertEqual(code, 0)
        self.assertEqual(orca.verbs(), ["terminal show"] * 3 + ["worktree list", "worktree rm"])

    def test_after_takes_a_closed_terminals_kept_record_as_released(self):
        orca = FakeOrcaCli(checkout(), terminal_open=1, closed_record=True)
        with patch("fleet.cli.cleanup.sleep"):
            code, _, _ = self.cleanup(FakeTracking(pull()), orca, "--act", "--after", "pane-one")
        self.assertEqual(code, 0)
        self.assertEqual(orca.verbs(), ["terminal show"] * 2 + ["worktree list", "worktree rm"])

    def test_after_gives_up_and_removes_nothing_while_the_terminal_stays_open(self):
        orca = FakeOrcaCli(checkout(), terminal_open=10**6)
        ticks = iter(range(0, 10**6, 600))
        with patch("fleet.cli.cleanup.sleep"), patch("fleet.cli.cleanup.clock", lambda: next(ticks)):
            code, _, err = self.cleanup(FakeTracking(pull()), orca, "--act", "--after", "pane-one")
        self.assertEqual(code, 1)
        self.assertIn("still open", err)
        self.assertNotIn("worktree rm", orca.verbs())

    def test_stale_tracking_is_refused(self):
        orca = FakeOrcaCli(checkout())
        code, _, err = self.cleanup(lambda request, timeout: io.BytesIO(b'{"data": null, "stale": true}'), orca, "--act")
        self.assertEqual(code, 1)
        self.assertIn("not available from tracking", err)
        self.assertEqual(orca.calls, [])
