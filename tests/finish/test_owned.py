from tempfile import TemporaryDirectory
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from fleet.finish.owned import checkout_exists, remove_rows
from fleet.github.checkout import PINNED, GitTimeout
from fleet.orca import OrcaError
from fleet.orca.adapter import run_command
from fleet.store import open_project


class RemovalTest(TestCase):
    def test_a_competing_claim_only_blocks_dependent_checkout_resources(self):
        database = Path(self.enterContext(TemporaryDirectory())) / "project.sqlite3"
        project = SimpleNamespace(database=database)
        with open_project(database) as store:
            store.record_owned(1, "terminal", "mac", "busy")
            store.record_owned(1, "terminal", "mac", "other")
            store.own_worktree(1, "mac", "/task", "task/a")
            store.record_owned(1, "terminal", "offline", "away")
        with patch("fleet.loop.run.ownership.guarded_close",
                   side_effect=[OrcaError("worker identity has a competing claim"), None]) as close:
            results = remove_rows(project, 1, lambda row: ("task/a", None), {"mac": object()}, {"offline"}, act=True)
        self.assertEqual([call.args[1] for call in close.call_args_list], ["busy", "other"])
        self.assertIn(("removed terminal other", False), results)
        self.assertIn(("keep terminal away: host offline is unavailable", True), results)
        self.assertEqual(sum("competing claim" in message for message, _ in results), 3)
        with open_project(database) as store:
            self.assertEqual({row.identity for row in store.owned(1)}, {"busy", "away", "/task", "task/a"})

    def test_earlier_remote_branch_only_clears_with_proof_of_absence(self):
        sha = "a" * 40
        ref = "refs/heads/task/old"
        cases = [
            ((0, ""), None),
            ((0, f"{sha}\t{ref}"), "the owned branch does not match the merged pull"),
            ((1, "offline"), "remote branch proof failed: offline"),
            (GitTimeout(["git", "ls-remote"], 30), "git ls-remote timed out"),
        ]
        for reply, reason in cases:
            with self.subTest(reason=reason), TemporaryDirectory() as root:
                project = SimpleNamespace(root=Path(root), database=Path(root) / "project.sqlite3")
                with open_project(project.database) as store:
                    store.record_owned(1, "remote_branch", "", "task/old")
                    store.record_owned(1, "pr", "", "9")
                reasons = {}
                with patch("fleet.finish.owned._credentials", return_value=()), patch(
                    "fleet.finish.owned.git", side_effect=[reply]
                ) as git:
                    results = remove_rows(project, 1, lambda row: ("task/new", sha), {}, set(),
                                          act=True, reasons=reasons)
                git.assert_called_once_with(project.root, *PINNED, "ls-remote", "--refs", "origin", ref)
                with open_project(project.database) as store:
                    remaining = {row.kind: row for row in store.owned(1)}
                if reason is None:
                    self.assertEqual(results, [("removed remote_branch task/old", False)])
                    self.assertEqual(remaining, {})
                    self.assertEqual(reasons, {})
                else:
                    self.assertEqual(results, [(f"keep remote_branch task/old: {reason}", True)])
                    self.assertEqual(set(remaining), {"remote_branch", "pr"})
                    self.assertEqual(reasons[remaining["remote_branch"]], reason)

    def test_batch_cleanup_keeps_an_initial_local_head_outside_the_merge(self):
        database = Path(self.enterContext(TemporaryDirectory())) / "project.sqlite3"
        project = SimpleNamespace(database=database, base_branch="main")
        with open_project(database) as store:
            store.record_owned(1, "local_branch", "mac", "task/a", head="a" * 40)
            with patch("fleet.finish.owned.host_git", return_value=(0, "a" * 40)) as command:
                results = remove_rows(project, 1, lambda row: ("task/a", "b" * 40), {"mac": object()}, set(),
                                      act=True, exact=True)
            self.assertTrue(results[0][1])
            self.assertEqual(command.call_count, 1)
            self.assertEqual(len(store.owned(1)), 1)

    def test_merged_cleanup_never_retries_a_refused_branch_deletion(self):
        database = Path(self.enterContext(TemporaryDirectory())) / "project.sqlite3"
        project = SimpleNamespace(database=database, base_branch="main")
        with open_project(database) as store:
            store.record_owned(1, "local_branch", "mac", "task/a", head="a" * 40)
        with patch("fleet.finish.owned.host_git", side_effect=[(0, "a" * 40), (1, "not fully merged")]) as command:
            results = remove_rows(project, 1, lambda row: ("task/a", "a" * 40), {"mac": object()}, set(), act=True)
        self.assertEqual(results, [("keep local_branch task/a: local branch cleanup failed: not fully merged", True)])
        self.assertEqual(command.call_count, 2)
        with open_project(database) as store:
            self.assertEqual(len(store.owned(1)), 1)


class CheckoutProbeTest(TestCase):
    def test_a_paired_host_reports_whether_the_checkout_exists(self):
        for reply, expected in (((0, "present\n"), True), ((0, "absent\n"), False)):
            orca = Mock(environment="Runner", timeout=60)
            orca.terminal_output.return_value = reply
            self.assertIs(checkout_exists(orca, "/task"), expected)
        for reply in ((1, "absent"), (0, "")):
            orca.terminal_output.return_value = reply
            with self.assertRaisesRegex(OrcaError, "cannot check whether /task exists"):
                checkout_exists(orca, "/task")

    def test_the_paired_probe_treats_only_a_missing_path_as_absent(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        (folder / "file").touch()
        orca = Mock(environment="Runner", timeout=60, terminal_output=run_command)
        for probe in (orca, None):
            self.assertTrue(checkout_exists(probe, str(folder / "file")))
            self.assertFalse(checkout_exists(probe, str(folder / "missing")))
            with self.assertRaises((OrcaError, NotADirectoryError)):
                checkout_exists(probe, str(folder / "file" / "child"))
