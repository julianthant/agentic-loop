from fleet.orca import Orca
from fleet.store import LeaseSession, open_project
from tests.cli.test_finish import FakeOrcaCli

from .support import REPO, LoopCase, row


class ClosedTicketTest(LoopCase):
    def close_ticket(self, *, merged=False):
        ticket = row(status="In Progress")
        ticket["state"] = "closed"
        ticket["card"].update(stage={"name": "Coding"}, agent={"text": "route"}, step={"text": "working"})
        if merged:
            pull = {"number": 2, "merged_at": "2026-01-01T00:00:00Z",
                    "head": {"ref": "task/a", "sha": "a" * 40, "repo": {"full_name": REPO}}}
            ticket["pull_request"] = pull
            self.tracking.pull_requests["2"] = pull
        self.tracking.rows = [ticket]
        self.open_lease(age=60)
        return ticket

    def test_closed_without_merge_stops_all_sessions_and_keeps_the_worktree(self):
        self.close_ticket()
        with open_project(self.project.database) as store:
            for role in ("advisor", "reviewer"):
                session = LeaseSession(f"ctx_{role}", f"pane_{role}", "mac", "other", "route", "normal")
                store.open_lease(1, role, repository=REPO, stage="Coding", session=session)
        orca = self.orcas["mac"]
        cli = FakeOrcaCli([{"path": "/checkouts/keep", "branch": "refs/heads/task/a"}])
        orca.call = Orca(cli).call
        orca.fail_next("stop_worker", code="dispatch_not_found")
        self.check()
        self.check()

        self.assertEqual(self.leases(), [])
        self.assertEqual([fields["dispatch"] for name, fields in orca.calls if name == "stop_worker"],
                         ["ctx_advisor", "ctx_reviewer", "ctx_old_1"])
        self.assertIn(("close_terminal", {"terminal": "pane_advisor"}), orca.calls)
        self.assertEqual(self.tracking.cards, [])
        self.assertEqual(cli.verbs(), [])

    def test_closed_after_merge_finishes_the_card_and_removes_only_proven_worktrees_once(self):
        ticket = self.close_ticket(merged=True)
        worktrees = [{"path": f"/checkouts/{path}", "branch": "refs/heads/task/a",
                      "projectId": f"github:{REPO}", "head": letter * 40}
                     for path, letter in (("published", "a"), ("unpublished", "b"))]
        cli = FakeOrcaCli(worktrees)
        self.orcas["mac"].call = Orca(cli).call
        self.check()
        self.check()

        self.assertEqual(self.leases(), [])
        self.assertEqual(ticket["card"], {"status": {"name": "Done"}, "stage": None, "agent": None, "step": None})
        self.assertEqual(len(self.tracking.cards), 4)
        self.assertEqual(cli.verbs(), ["worktree list", "worktree rm"])
        self.assertEqual(cli.worktrees, worktrees[1:])
        self.assertTrue(any("keep /checkouts/unpublished" in message for message in self.logs))

    def test_retries_merged_cleanup_after_the_lease_is_gone(self):
        self.close_ticket(merged=True)
        pulls = self.tracking.pull_requests
        self.tracking.pull_requests = {}
        cli = FakeOrcaCli()
        self.orcas["mac"].call = Orca(cli).call
        self.tracking.rows[0]["pull_request"] = {"number": 2, "state": "MERGED"}

        self.check()
        self.assertEqual(self.leases(), [])
        self.assertEqual(self.tracking.cards, [])
        self.tracking.pull_requests = pulls
        self.clock.now += 61
        self.check()
        self.assertEqual(self.tracking.cards[-1], (1, "step", None))
