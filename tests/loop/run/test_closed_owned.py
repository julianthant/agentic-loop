from unittest.mock import Mock

from fleet.orca import OrcaError
from fleet.store import open_project

from .support import LoopCase, row


class ClosedOwnedTest(LoopCase):
    def setUp(self):
        super().setUp()
        self.ticket = row(status="Done") | {"state": "closed", "pull_request": {"number": 9, "state": "MERGED"}}
        self.tracking.rows = []
        self.tracking.issue = Mock(return_value=self.ticket)
        self.tracking.fresh_issue = Mock(return_value=self.ticket)
        self.tracking.pull_requests["2"] = {"number": 2, "state": "closed", "merged_at": None}

    def record(self):
        with open_project(self.project.database) as store:
            store.record_owned(1, "pr", "", "2")
            store.record_owned(1, "remote_branch", "", "task/a")

    def kinds(self):
        with open_project(self.project.database) as store:
            return [item.kind for item in store.owned(1)]

    def reads(self):
        return self.tracking.issue.call_count, self.tracking.fresh_issue.call_count

    def test_absent_resources_are_logged_once_and_leave_no_numbered_reads(self):
        self.record()
        with open_project(self.project.database) as store:
            store.record_owned(1, "worktree", "mac", "/gone", "task/a")
            store.record_owned(1, "terminal", "mac", "gone")
        orca = self.orcas["mac"]
        orca.call = Mock(side_effect=OrcaError("missing", "selector_not_found"))
        self.check()
        self.assertEqual(self.kinds(), [])
        self.assertEqual(self.reads(), (1, 1))
        self.clock.now += 3600
        self.check()
        self.assertEqual(self.reads(), (1, 1))
        for kind in ("worktree", "terminal", "pr", "remote_branch"):
            self.assertEqual(sum(f"forgot {kind} " in line for line in self.logs), 1)
        orca.call.assert_called_once_with("worktree", "show", "--worktree", "path:/gone")

    def test_idle_check_does_not_read_a_closed_ticket(self):
        self.tracking.rows = [self.ticket]
        self.check()
        self.assertEqual(self.reads(), (0, 0))
