from unittest.mock import patch

from fleet.loop.run._receipt import MISMATCH
from fleet.loop.run.closed import finish_closed
from fleet.store import open_project
from fleet.store.events import ProjectEvents

from .support import REPO
from .test_landing import LandingCase
from .test_rounds import BRANCH


class MergedSettleTest(LandingCase):
    def closed(self, state="MERGED"):
        pull = {"number": 16, "state": state, "base": {"ref": "main"},
                "head": {"ref": BRANCH, "sha": self.ticket().head_sha, "repo": {"full_name": REPO}}}
        self.tracking.pull_requests["16"] = pull
        self.tracking.rows[0].update(state="closed", pull_request=pull, card={"status": {"name": "Done"}})

    def merged_pull(self, number, sha):
        pull = {"number": number, "state": "MERGED", "base": {"ref": "main"},
                "head": {"ref": BRANCH, "sha": sha, "repo": {"full_name": REPO}}}
        self.tracking.pull_requests[str(number)] = pull
        with open_project(self.project.database) as store:
            store.record_owned(1, "pr", "", str(number))
        return pull

    def assert_owned_cleared(self):
        with open_project(self.project.database) as store:
            self.assertEqual(store.owned(1), [])

    def assert_settled(self):
        with open_project(self.project.database) as store:
            self.assertIsNone(store.ticket_round(REPO, 1))
        events = ProjectEvents(self.project.database, REPO).page()
        self.assertEqual([event["text"] for event in events if "merged" in event["text"]], ["PR #16 merged"])

    def batch(self):
        self.approve()
        self.closed()
        head = self.ticket().head_sha
        batch = self.command("commit-tree", f"{head}^{{tree}}", "-p", head, "-m", "Batch")
        merge = self.command("commit-tree", f"{batch}^{{tree}}", "-p", self.base, "-p", batch, "-m", "Merge batch")
        self.command("push", "origin", f"{merge}:refs/heads/main")
        self.command("fetch", "origin", "main", path=self.project.root)
        pull = self.tracking.pull_requests["16"]
        pull["head"].update(ref="task/group/batch", sha=batch)
        pull["merge_commit_sha"] = merge
        return pull

    def test_contained_batch_settles_and_cleans_only_the_task_head_once(self):
        self.batch()
        head = self.ticket().head_sha
        with (patch("fleet.loop.run.closed.finish_closed", wraps=finish_closed) as cleanup,
              patch("fleet.finish.owned.remove_one") as remove):
            self.check()
            self.check()
            cleanup.assert_called_once()
            self.assertTrue(remove.called)
            for call in remove.call_args_list:
                self.assertEqual(call.args[-2:], (BRANCH, head))
        self.assert_settled()
        self.assert_owned_cleared()

    def test_base_tip_and_batch_head_cannot_substitute_for_the_reported_merge(self):
        pull = self.batch()
        merge = pull["merge_commit_sha"]
        with patch("fleet.finish.owned.remove_one") as remove:
            for sha in (self.base, "f" * 40, None):
                pull["merge_commit_sha"] = sha
                self.check()
                self.assertEqual(self.ticket().blocked, MISMATCH)
                remove.assert_not_called()
            pull["merge_commit_sha"] = merge
            self.check()
        self.assert_settled()
        self.assert_owned_cleared()

    def test_open_issue_rechecks_held_batch_and_retries_cleanup_with_task_proof(self):
        pull = self.batch()
        self.tracking.rows[0]["state"] = "open"
        head = self.ticket().head_sha
        pull["base"]["ref"] = "other"
        self.check()
        self.assertEqual(self.ticket().blocked, MISMATCH)
        pull["base"]["ref"] = "main"
        with patch("fleet.loop.run.closed.clean_owned", return_value=[("keep worktree", True)]):
            self.check()
        self.assert_settled()
        with patch("fleet.finish.owned.remove_one") as remove:
            self.check()
            self.assertTrue(remove.called)
            for call in remove.call_args_list:
                self.assertEqual(call.args[-2:], (BRANCH, head))
        self.assert_owned_cleared()

    def test_merge_settles_once_even_when_resource_cleanup_needs_a_retry(self):
        self.approve()
        self.closed()
        with patch("fleet.loop.run.closed.clean_owned", return_value=[("keep worktree", True)]) as cleanup:
            self.check()
            cleanup.assert_called_once()
        self.assert_settled()
        self.check()
        self.assert_settled()

    def test_reconcile_finds_existing_landing_outside_the_issue_sample(self):
        self.approve()
        self.closed()
        ticket = self.tracking.rows.pop()
        self.tracking.issue = self.tracking.fresh_issue = lambda repo, number: ticket
        with (patch("fleet.loop.run.closed.finish_closed", wraps=finish_closed) as cleanup,
              patch("fleet.finish.owned.remove_one")):
            self.check()
            self.check()
            cleanup.assert_called_once()
        self.assert_settled()

    def test_closed_issue_with_open_pull_keeps_push_and_one_decision(self):
        self.review_push()
        self.closed("open")
        for _ in range(2):
            flags = [flag for flag in self.check()["decisions"] if flag.get("issue") == 1]
            self.assertEqual([flag["reason"] for flag in flags], ["Issue #1 is closed but PR #16 is open"])
            self.assertEqual(self.ticket().state, "push")
        self.closed()
        with patch("fleet.finish.owned.remove_one"):
            self.check()
        self.assert_settled()

    def test_parked_coder_cleanup_cannot_keep_a_merged_round_in_flight(self):
        self.approve()
        self.closed()
        with patch("fleet.loop.run.closed.parking.close", side_effect=OSError("host unavailable")) as close:
            self.check()
            close.assert_called_once()
        self.assert_settled()

    def test_a_different_merged_head_does_not_retire_the_round(self):
        self.approve()
        self.closed()
        self.tracking.pull_requests["16"]["head"]["sha"] = self.reviewed
        with patch("fleet.loop.run.closed.clean_owned") as cleanup:
            self.check()
            cleanup.assert_not_called()
        self.assertEqual(self.ticket().state, "landing")
        [flag] = [flag for flag in self.check()["decisions"] if flag.get("issue") == 1]
        self.assertIn("different head or base", flag["reason"])
        self.assertEqual(self.ticket().blocked, flag["reason"])

    def test_open_issue_merge_settles_before_cleanup_and_retries_cleanup(self):
        self.approve()
        self.merged_pull(16, self.ticket().head_sha)
        with patch("fleet.loop.run.closed.clean_owned", return_value=[("keep worktree", True)]) as cleanup:
            self.check()
            self.assertTrue(cleanup.called)
        self.assert_settled()
        with patch("fleet.finish.owned.remove_one"):
            self.check()
        self.assert_owned_cleared()
        self.assert_settled()

    def test_open_issue_unrelated_merged_receipt_listed_first_does_not_hide_the_round_merge(self):
        self.approve()
        self.tracking.pull_requests.clear()
        self.merged_pull(15, self.reviewed)
        self.merged_pull(16, self.ticket().head_sha)
        with patch("fleet.finish.owned.remove_one"):
            self.check()
        self.assert_settled()

    def test_closed_issue_unrelated_merged_receipt_listed_first_does_not_hide_the_round_merge(self):
        self.approve()
        self.tracking.pull_requests.clear()
        unrelated = self.merged_pull(15, self.reviewed)
        self.merged_pull(16, self.ticket().head_sha)
        self.closed()
        self.tracking.rows[0]["pull_request"] = unrelated
        with patch("fleet.finish.owned.remove_one"):
            self.check()
        self.assert_settled()

    def test_closed_issue_reports_open_recorded_pull_when_linked_pull_is_closed(self):
        self.review_push()
        self.closed("open")
        with open_project(self.project.database) as store:
            store.record_owned(1, "pr", "", "16")
        self.tracking.rows[0]["pull_request"] = {"number": 15, "state": "CLOSED"}
        self.check()
        for _ in range(2):
            flags = [flag for flag in self.check()["decisions"] if flag.get("issue") == 1]
            self.assertEqual([flag["reason"] for flag in flags], ["Issue #1 is closed but PR #16 is open"])
            self.assertEqual(self.ticket().state, "push")

    def test_older_merge_keeps_current_pull_through_landing_and_closed_retry_until_merge(self):
        self.approve()
        older = self.merged_pull(15, self.reviewed)
        current = self.merged_pull(16, self.ticket().head_sha)
        current["state"] = "open"
        self.tracking.rows[0]["pull_request"] = older
        for _ in range(2):
            self.check()
            self.assertIsNone(self.ticket().blocked)
        self.tracking.rows[0]["state"] = "closed"
        self.check()
        for phase in ("landing", "landing_retry"):
            if phase == "landing_retry":
                with open_project(self.project.database) as store:
                    self.assertTrue(store.enter_landing(self.ticket(), phase))
            for _ in range(2):
                flags = [flag for flag in self.check()["decisions"] if flag.get("issue") == 1]
                self.assertEqual([flag["reason"] for flag in flags], ["Issue #1 is closed but PR #16 is open"])
                self.assertEqual(self.ticket().state, phase)
                self.assertIsNone(self.ticket().blocked)
                with open_project(self.project.database) as store:
                    self.assertEqual({item.identity for item in store.owned(1) if item.kind == "pr"}, {"15", "16"})
        current["state"] = "MERGED"
        with patch("fleet.finish.owned.remove_one"):
            self.check()
            self.assertFalse([flag for flag in self.check()["decisions"] if flag.get("issue") == 1])
        self.assert_settled()
        self.assert_owned_cleared()

    def test_linked_merge_retains_its_receipt_for_open_issue_cleanup_retry(self):
        self.approve()
        self.merged_pull(15, self.reviewed)
        self.closed()
        self.tracking.rows[0]["state"] = "open"
        with open_project(self.project.database) as store:
            for item in store.owned(1):
                if item.kind == "pr" and item.identity == "16":
                    store.forget_owned(item)
        with patch("fleet.loop.run.closed.clean_owned", return_value=[("keep worktree", True)]):
            self.check()
        self.assert_settled()
        with open_project(self.project.database) as store:
            self.assertEqual([item.identity for item in store.owned(1) if item.kind == "pr"], ["16"])
        with patch("fleet.finish.owned.remove_one"):
            self.check()
        self.assert_owned_cleared()

    def test_open_issue_still_requires_an_explicit_merge_base(self):
        self.approve()
        pull = self.merged_pull(16, self.ticket().head_sha)
        del pull["base"]
        self.check()
        self.assertIn("different head or base", self.ticket().blocked)
