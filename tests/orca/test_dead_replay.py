import unittest

from fleet.orca import Orca, OrcaError
from fleet.orca.launch import launch_operation
from tests.orca.support import Runner, ok
from tests.orca.test_worker_start import active, fail, launch


class ReplayTest(unittest.TestCase):
    def test_stale_rename_cannot_replace_a_live_pane_under_a_new_handle(self):
        listing = {"hostScope": {"hostIds": ["h"]},
                   "terminals": [{"handle": "t2", "recordedPaneKey": "p1"}]}
        runner = Runner(active(), launch(host="h"), fail("terminal_handle_stale"), ok(listing))
        with self.assertRaisesRegex(OrcaError, "pane may still be live") as caught:
            Orca(runner).start_worker(
                worktree="/w", agent="grok", model="grok-4.7", effort=None, brief="task", title="t",
                request="k", run="run_1", account="system", goal_first=True,
                operation=launch_operation("k", 1765000000000))
        self.assertFalse(caught.exception.refused)
        self.assertEqual([argv[2] for argv in runner.calls], ["list", "launch", "rename", "list"])
