from .test_metadata_recheck import REWRITTEN_AT, check, landing
from .test_metadata_round import CorrectionCase


class MetadataRaceTest(CorrectionCase):
    def test_restored_body_after_synchronize_refuses_handback_even_in_the_same_second(self):
        _, owner = self.failed_metadata()
        self.body.write_text("Title: Task\n\nCorrection.")
        self.prepare(owner)
        prepared = self.pr["body"]
        self.edit("Intervening body", at=REWRITTEN_AT)
        head = self.empty_commit()
        self.runs(landing(head, REWRITTEN_AT, number=103))
        self.required = [check(bucket="pass", run=103)]
        self.edit(prepared, at=REWRITTEN_AT)
        self.pr["userContentEdits"] = {"totalCount": 3, "nodes": [{"id": "3"}]}
        code, output = self.invoke("--pushed", head, owner=owner)
        self.assertEqual(code, 1, output)
        self.assertIn("changed", output)
        self.assertEqual((self.owner(), self.merges()), (owner, []))

    def test_restored_title_after_handback_holds_landing(self):
        _, owner = self.failed_metadata()
        self.body.write_text("Title: Task\n\nCorrection.")
        head = self.correct(owner)
        self.pr["titleEdits"] = {"nodes": [{"id": "restored", "createdAt": REWRITTEN_AT}]}
        self.runs(landing(head, REWRITTEN_AT, number=103))
        self.required = [check(bucket="pass", run=103)]
        self.polls()
        self.assertIn("changed", self.ticket().blocked)
        self.assertEqual(self.merges(), [])

    def test_missing_edit_history_cannot_confirm_preparation(self):
        _, owner = self.failed_metadata()
        self.body.write_text("Title: Task\n\nCorrection.")
        write = self.github_rest

        def without_history(*args):
            result = write(*args)
            self.pr["userContentEdits"] = None
            return result

        from unittest.mock import patch
        with patch("fleet.github.client.GitHub.rest", side_effect=without_history):
            self.assertEqual(self.invoke("--prepare-metadata", owner=owner)[0], 1)
        self.assertEqual(self.owner(), owner)
