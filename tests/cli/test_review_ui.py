from tests.cli.test_review import CODER, SHA, CommandCase


class UiReviewCommandTest(CommandCase):
    def test_a_ui_ticket_starts_a_ui_reviewer(self):
        self.tracking.body = "Kind: UI\nTier: normal"
        code, output = self.invoke("review", SHA)
        self.assertEqual(code, 0, output)
        [start] = self.orca.starts
        self.assertEqual(start["agent"], "claude")
        self.assertIn("ui-review skill", start["brief"])
        self.assertIn("as rendered", start["brief"])

    def test_a_ui_ticket_has_no_reviewer_when_the_project_turns_ui_review_off(self):
        self.tracking.project["ui_review"] = False
        for body in ("Kind: UI\nTier: normal", "Tier: UI, simple"):
            with self.subTest(body=body):
                self.tracking.body = body
                code, output = self.invoke("review", SHA)
                self.assertEqual((code, self.orca.starts), (0, []))
                self.assertIn("no reviewer", output)

    def test_a_backend_reviewer_brief_does_not_load_ui_review(self):
        code, output = self.invoke("review", SHA)
        self.assertEqual(code, 0, output)
        self.assertNotIn("ui-review", self.orca.starts[0]["brief"])

    def test_a_green_ui_head_clears_without_authorship_or_a_lease_write_when_ui_review_is_off(self):
        self.tracking.body = "Kind: ui\nTier: normal"
        self.tracking.project["ui_review"] = False
        for legacy in (True, False):
            with self.subTest(legacy=legacy):
                self.tracking.legacy = legacy
                self.tracking.coder_sessions = [{"dispatch": "ctx_1", "route": CODER["route"], "started_at": 1.0,
                                                 "base": None}]

                code, output = self.invoke("review", SHA)

                self.assertEqual(code, 0, output)
                self.assertIn("UI ticket", output)
                self.assertEqual((self.orca.starts, self.tracking.writes), ([], []))

    def test_a_red_ui_head_still_fails(self):
        self.tracking.body = "Kind: ui\nTier: normal"
        self.tracking.runs[1]["conclusion"] = "failure"

        code, output = self.invoke("review", SHA)

        self.assertEqual(code, 1, output)
        self.assertNotIn("UI ticket", output)
