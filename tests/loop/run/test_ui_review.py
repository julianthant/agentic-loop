import unittest
from dataclasses import replace
from time import time

from fleet.github.client import GitHubError
from fleet.loop.decide.ui_review import skips_review
from fleet.loop.run.briefs import reviewer_brief
from fleet.store.accounts import AccountKey, UsageReading

from .support import MACHINE, REPO, ROUTE
from .test_review_rounds import ReviewCase
from .test_rounds import SHA, run

CLAUDE = "claude/opus/medium"
UI_BODY = "Tier: normal\nKind: ui\nBranch: `task/a`"


class SkipsReviewTest(unittest.TestCase):
    def test_only_a_ui_ticket_with_the_setting_off_skips_review(self):
        cases = [("ui", True, False), ("UI", False, True), ("ui", False, True),
                 ("backend", False, False), ("backend", True, False), ("docs", False, False)]
        for kind, enabled, skipped in cases:
            with self.subTest(kind=kind, enabled=enabled):
                self.assertEqual(skips_review(kind, enabled), skipped)


class UiBriefTest(unittest.TestCase):
    def test_a_ui_reviewer_loads_ui_review_and_judges_the_rendered_interface(self):
        brief = reviewer_brief(REPO, 1, SHA, kind="ui")
        self.assertIn("Role: load the reviewer skill.", brief)
        self.assertIn("ui-review skill", brief)
        self.assertIn("as rendered", brief)
        self.assertIn("read-only", brief)
        self.assertIn("decision", brief)

    def test_a_backend_reviewer_brief_does_not_mention_ui_review(self):
        self.assertNotIn("ui-review", reviewer_brief(REPO, 1, SHA))
        self.assertNotIn("ui-review", reviewer_brief(REPO, 1, SHA, kind="backend"))


class UiReviewLoopTest(ReviewCase):
    def setUp(self):
        super().setUp()
        self.loop.machine = {**MACHINE, "tiers": {**MACHINE["tiers"], "normal": [ROUTE, CLAUDE]},
                             "accounts": {**MACHINE["accounts"], "acct-claude": {"agent": "claude", "hosts": ["mac"]}}}
        self.accounts.record_pass({AccountKey("mac", "claude", "acct-claude"): UsageReading(time(), ())}, now=time())
        self.tracking.rows[0]["body"] = UI_BODY

    def test_a_green_ui_head_starts_a_ui_reviewer_on_a_claude_route(self):
        self.green()
        self.check()
        [started] = self.reviewers()
        self.assertIn("ui-review skill", started["brief"])
        lease = self.reviewer()
        self.assertEqual((lease.commit, lease.session.route), (SHA, CLAUDE))
        self.assertNotEqual(self.ticket().state, "push")

    def test_a_ui_push_verdict_settles_like_any_other_ticket(self):
        self.green()
        self.check()
        self.verdict("PUSH")
        for _ in range(3):
            self.check()
        self.assertEqual(self.ticket().state, "push")
        self.assertEqual([row[1] for row in self.recorded()], ["PUSH"])

    def test_the_project_setting_off_clears_a_green_ui_head_without_a_reviewer(self):
        self.loop.projects = [replace(self.project, ui_review=False)]
        self.green()
        self.check()
        self.assertEqual((self.reviewers(), self.ticket().state), ([], "push"))


class UiClearanceTest(ReviewCase):
    def setUp(self):
        super().setUp()
        self.loop.projects = [replace(self.project, ui_review=False)]
        self.tracking.rows[0]["body"] = UI_BODY

    def test_a_moved_branch_holds_ui_clearance_with_one_decision(self):
        self.push()
        self.remote_head.return_value = "8" * 40
        self.runs(run(conclusion="success"))
        for _ in range(3):
            result = self.check()
        self.assertEqual(self.ticket().state, "ci_green")
        self.assertEqual([entry["reason"][:30] for entry in result["decisions"]], ["task/a moved from the handed-o"])

    def test_an_unavailable_head_defers_ui_clearance(self):
        self.push()
        self.remote_head.side_effect = GitHubError("GitHub is down")
        self.runs(run(conclusion="success"))
        for _ in range(3):
            self.check()
        self.assertEqual((self.ticket().state, self.ticket().blocked, self.leases()), ("ci_green", None, []))
