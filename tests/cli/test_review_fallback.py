from tests.cli.test_review import SHA, CommandCase


class ReviewerFallbackTest(CommandCase):
    def test_green_head_takes_same_model_when_other_seats_are_exhausted(self):
        self.tracking.accounts[1]["available"] = False

        code, output = self.invoke("review", SHA)

        self.assertEqual(code, 0, output)
        [start] = self.orca.starts
        reviewer = self.tracking.lease("reviewer")
        self.assertEqual(start["model"], self.tracking.lease("coder")["session"]["route"].split("/")[1])
        self.assertIn("same_model_fallback", start["brief"])
        self.assertTrue(reviewer["same_model_fallback"])
