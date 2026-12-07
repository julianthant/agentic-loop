from unittest.mock import patch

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

    def test_a_reserved_fallback_replays_after_the_lease_write_reply_is_lost(self):
        self.tracking.accounts[1]["available"] = False
        write = self.tracking.write

        def lose_reply(body):
            write(body)
            raise ConnectionError("reply lost")

        with patch.object(self.tracking, "write", side_effect=lose_reply):
            code, output = self.invoke("review", SHA)
        self.assertEqual(code, 1, output)
        self.assertIn("reply lost", output)

        code, output = self.invoke("review", SHA)
        self.assertEqual(code, 0, output)
        self.assertEqual(len(self.orca.starts), 1)
        self.assertTrue(self.tracking.lease("reviewer")["same_model_fallback"])

    def test_quota_on_both_models_returns_retryable_wait(self):
        for account in self.tracking.accounts:
            account["available"] = False

        code, output = self.invoke("review", SHA)

        self.assertEqual(code, 75, output)
        self.assertIn("quota exhausted", output)
        self.assertEqual(self.orca.starts, [])
