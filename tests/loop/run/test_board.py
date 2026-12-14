from fleet.store import open_project

from .support import LoopCase, REPO, row


class BoardTest(LoopCase):
    def test_hold_labels_prevent_start_restart_and_dependency_resume(self):
        self.tracking.rows = [row(i) | {"labels": [{"name": label}]}
                              for i, label in enumerate(("held", "later") * 3, 1)]
        for issue in range(3, 7):
            self.open_lease(issue=issue, age=1200)
        with open_project(self.project.database) as store:
            for lease in store.list_leases():
                if lease.issue >= 5:
                    store.complete_round(REPO, lease.issue, dispatch=lease.session.dispatch,
                                         terminal=lease.session.terminal, branch="task/a", worktree="/saved",
                                         blocked="Waiting on: ticket:7")
        self.tracking.rows.append(row(7) | {"state": "closed"})
        for _ in range(2):
            actions = self.check()["actions"]
            self.assertFalse([a for a in actions if a["kind"] in ("start", "restart", "resume_blocked")])
        self.assertEqual(self.leases(), [])
        self.assertEqual(self.orcas["mac"].workers, [])
