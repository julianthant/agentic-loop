from fleet.loop.run.inputs import TrackingError
from fleet.orca import Orca, OrcaError
from fleet.store import LeaseSession, coder_sessions, open_project
from tests.cli.test_finish import FakeOrcaCli

from .support import REPO, LoopCase, row


class ClosedTicketCase(LoopCase):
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


class ClosedTicketTest(ClosedTicketCase):
    def history(self, number=1):
        with open_project(self.project.database) as store:
            return [entry["dispatch"] for entry in coder_sessions(store, number)]

    def looked_up(self, found):
        def issue(repo, number):
            if number not in found:
                raise TrackingError(f"no tracking row for #{number}")
            return found[number]
        self.tracking.rows = []
        self.tracking.issue = self.tracking.fresh_issue = issue

    def test_coder_sessions_outlive_their_lease_and_go_when_the_issue_closes(self):
        self.close_ticket()
        with open_project(self.project.database) as store:
            store.delete_lease(1, "coder")
        kept = self.history()
        self.check()

        self.assertEqual(kept, ["ctx_old_1"])
        self.assertEqual(self.history(), [])

    def test_closure_found_only_by_its_own_lookup_clears_history_once_the_lease_is_released(self):
        closed = self.close_ticket()
        self.looked_up({1: closed})
        self.check()
        self.check()

        self.assertEqual(self.leases(), [])
        self.assertEqual(self.history(), [])

    def test_released_tickets_outside_the_sample_keep_history_until_closure_is_confirmed(self):
        for number in (1, 2, 3):
            self.open_lease(age=60, issue=number)
            with open_project(self.project.database) as store:
                store.delete_lease(number, "coder")
        closed, still_open = row(1, status="Todo"), row(2, status="In Progress")
        closed["state"] = "closed"
        self.looked_up({1: closed, 2: still_open})
        self.check()

        self.assertEqual([self.history(number) for number in (1, 2, 3)], [[], ["ctx_old_2"], ["ctx_old_3"]])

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
        with patch("fleet.loop.run.ownership.local_store", side_effect=AssertionError("wrong accounts store")):
            self.check()
            self.check()

        self.assertEqual(self.leases(), [])
        self.assertEqual(ticket["card"], {"status": {"name": "Done"}, "stage": None, "agent": None, "step": None})
        self.assertEqual(len(self.tracking.cards), 4)
        self.assertEqual(cli.verbs(), ["worktree list", "worktree rm"])
        self.assertEqual(cli.worktrees, worktrees[1:])
        self.assertTrue(any("keep /checkouts/unpublished" in message for message in self.logs))

    def test_retries_merged_cleanup_after_the_lease_is_gone(self):
        ticket = self.close_ticket(merged=True)
        pulls = self.tracking.pull_requests
        self.tracking.pull_requests = {}
        cli = FakeOrcaCli()
        self.orcas["mac"].call = Orca(cli).call
        ticket["pull_request"] = {"number": 2, "state": "MERGED"}

        self.check()
        self.assertEqual(self.leases(), [])
        self.assertEqual(ticket["card"]["status"], {"name": "Done"})
        self.assertEqual(cli.verbs(), [])
        self.tracking.pull_requests = pulls
        self.clock.now += 61
        self.check()
        self.assertEqual(cli.verbs(), ["worktree list"])
        self.assertEqual(len(self.tracking.cards), 4)

    def test_closed_ticket_outside_the_issue_sample_releases_its_lease(self):
        ticket = self.close_ticket()
        self.tracking.issues = lambda repo: []
        self.assertEqual(self.tracking.issue(REPO, ticket["number"]), ticket)

        self.check()

        self.assertEqual(self.leases(), [])
        self.assertIn(("stop_worker", {"dispatch": "ctx_old_1", "terminal": "term_old_1"}), self.orcas["mac"].calls)

    def test_retries_removal_of_a_proven_worktree_after_orca_refuses_it(self):
        ticket = self.close_ticket(merged=True)
        worktree = {"path": "/checkouts/published", "branch": "refs/heads/task/a",
                    "projectId": f"github:{REPO}", "head": "a" * 40}
        cli = FakeOrcaCli([worktree], refuse_rm="worktree is busy")
        self.orcas["mac"].call = Orca(cli).call
        self.check()
        self.assertEqual(cli.worktrees, [worktree])
        self.assertEqual(ticket["card"]["status"], {"name": "Done"})

        cli.refuse_rm = None
        self.clock.now += 61
        self.check()
        self.assertEqual(cli.worktrees, [])
        self.assertEqual(cli.verbs().count("worktree rm"), 2)
        self.assertEqual(len(self.tracking.cards), 4)

    def test_foreign_merge_does_not_remove_a_local_worktree_with_the_same_pr_number(self):
        ticket = self.close_ticket(merged=True)
        ticket["pull_request"] = {"number": 2, "state": "MERGED", "repository": {"nameWithOwner": "other/project"}}
        cli = FakeOrcaCli([{"path": "/checkouts/local", "branch": "refs/heads/task/a",
                            "projectId": f"github:{REPO}", "head": "a" * 40}])
        self.orcas["mac"].call = Orca(cli).call

        self.check()

        self.assertEqual(len(cli.worktrees), 1)
        self.assertEqual(cli.verbs(), [])
        self.assertEqual(ticket["card"]["status"], {"name": "Done"})


class ClosedTicketTwoHostTest(ClosedTicketCase):
    hosts = ("mac", "pc")

    def test_offline_host_does_not_block_reachable_cleanup_or_card_completion(self):
        ticket = self.close_ticket(merged=True)
        worktree = {"path": "/checkouts/published", "branch": "refs/heads/task/a",
                    "projectId": f"github:{REPO}", "head": "a" * 40}
        local, remote = FakeOrcaCli([worktree]), FakeOrcaCli([worktree])
        self.orcas["mac"].call = Orca(local).call

        def unavailable(*args):
            raise OrcaError("host did not answer")

        self.orcas["pc"].call = unavailable
        self.check()
        self.assertEqual(local.worktrees, [])
        self.assertEqual(ticket["card"]["status"], {"name": "Done"})

        self.orcas["pc"].call = Orca(remote).call
        self.clock.now += 61
        self.check()
        self.assertEqual(remote.worktrees, [])
        self.assertEqual(local.verbs(), ["worktree list", "worktree rm"])
        self.assertEqual(len(self.tracking.cards), 4)


class ReopenTest(ClosedTicketTest):
    def test_a_ticket_reopened_before_closed_reconciliation_takes_its_lock_keeps_its_coder(self):
        self.close_ticket()
        reopened = dict(self.tracking.rows[0], state="open")
        self.tracking.fresh_issue = lambda repo, number: reopened
        self.check()
        self.assertEqual([lease.issue for lease in self.leases()], [1])
