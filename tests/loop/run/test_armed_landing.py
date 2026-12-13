from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import patch

from .test_landing import LandingCase


class ArmedLandingTest(LandingCase):
    def setUp(self):
        super().setUp()
        self.approve()
        self.head = self.remote_sha()
        enabled = datetime.fromtimestamp(self.clock.now, UTC).isoformat()
        self.pr.update(isDraft=False, autoMergeRequest={"enabledAt": enabled})
        self.commands = self.enterContext(patch("fleet.github.landing.gh", side_effect=self.disable))

    def disable(self, args, data):
        self.assertEqual(args[:3], ["pr", "merge", "16"])
        self.assertIn("--disable-auto", args)
        self.assertFalse(self.pr["isDraft"])
        self.pr["autoMergeRequest"] = None
        return SimpleNamespace(returncode=0)

    def github_query(self, query, variables):
        if "convertPullRequestToDraft" in query:
            self.assertIsNone(self.pr["autoMergeRequest"])
        else:
            self.assertIn("mergeable", query)
            self.assertIn("mergeStateStatus", query)
        return super().github_query(query, variables)

    def assert_conflict_round(self):
        self.check()
        self.commands.assert_called_once()
        self.assertTrue(self.pr["isDraft"])
        ticket = self.ticket()
        self.assertEqual((ticket.state, ticket.head_sha), ("landing_retry", self.head))
        self.assertIn("conflict", ticket.notes.lower())
        self.assertIn("origin/main", ticket.notes)
        self.check()
        self.assertEqual(self.ticket().source, "landing")

    def test_conflicting_armed_pull_pins_the_new_base_for_resolution(self):
        self.command("switch", "main")
        base = self.commit_file("task.txt", "competing change\n")
        self.command("push", "origin", "main")
        self.command("switch", self.ticket().branch)
        self.pr.update(mergeable="CONFLICTING", mergeStateStatus="UNKNOWN")
        self.assert_conflict_round()
        self.assertEqual(self.ticket().landing_base, base)

    def test_dirty_alone_reports_a_conflict(self):
        self.pr.update(mergeStateStatus="DIRTY")
        self.assert_conflict_round()

    def test_other_states_and_wrong_head_wait_without_writes(self):
        for mergeable, status, head in [
            ("MERGEABLE", "CLEAN", self.head), ("UNKNOWN", "BLOCKED", self.head),
            ("UNKNOWN", "UNKNOWN", self.head), (None, None, self.head),
            ("CONFLICTING", "DIRTY", self.reviewed),
        ]:
            with self.subTest(mergeable=mergeable, status=status):
                self.pr.update(mergeable=mergeable, mergeStateStatus=status, headRefOid=head)
                self.assertEqual(self.check()["decisions"], [])
                self.commands.assert_not_called()
                self.assertFalse(self.pr["isDraft"])
                self.assertEqual(self.ticket().state, "landing")

    def test_unconfirmed_disable_cannot_draft_or_start_a_coder(self):
        self.pr.update(mergeable="CONFLICTING")
        self.commands.side_effect = None
        self.commands.return_value = SimpleNamespace(returncode=0)
        self.check()
        self.commands.assert_called_once()
        self.assertFalse(self.pr["isDraft"])
        self.assertEqual(self.ticket().state, "landing")

    def test_stuck_auto_merge_surfaces_state_only_after_the_armed_timeout(self):
        self.clock.now += 20 * 60
        enabled = datetime.fromtimestamp(self.clock.now, UTC).isoformat()
        self.pr.update(autoMergeRequest={"enabledAt": enabled}, mergeable="UNKNOWN", mergeStateStatus="BLOCKED")
        self.check()
        self.assertEqual(self.check()["decisions"], [])
        self.clock.now += 16 * 60
        self.check()
        [decision] = self.check()["decisions"]
        self.assertEqual((decision["issue"], decision["condition"]), (1, "landing"))
        self.assertIn("auto-merge", decision["reason"])
        self.assertIn("BLOCKED", decision["reason"])
        self.assertIn("UNKNOWN", decision["reason"])
        self.commands.assert_not_called()
        self.assertEqual(self.ticket().state, "landing")
