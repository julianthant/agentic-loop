from unittest.mock import patch

from .support import row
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

        with patch("fleet.github.client.GitHub.rest", side_effect=without_history):
            self.assertEqual(self.invoke("--prepare-metadata", owner=owner)[0], 1)
        self.assertEqual(self.owner(), owner)

    def resume(self, owner):
        before = self.ticket()
        code, output = self.invoke("--blocked", "Waiting on: issue:2", owner=owner)
        self.assertEqual(code, 0, output)
        self.tracking.rows.append(row(2, status="In Progress") | {"state": "closed"})
        self.polls(4)
        resumed = self.ticket()
        self.assertEqual((resumed.source, resumed.head_sha, resumed.failure, resumed.notes),
                         ("landing", before.head_sha, before.failure, before.notes))
        self.assertIn("--prepare-metadata", self.coders()[-1]["brief"])
        self.assertIn(before.notes, self.coders()[-1]["brief"])
        return self.owner()

    def test_dependency_resume_still_requires_preparation(self):
        _, owner = self.failed_metadata()
        resumed = self.resume(owner)
        code, output = self.invoke("--pushed", self.empty_commit(), owner=resumed)
        self.assertEqual(code, 1, output)
        self.assertIn("--prepare-metadata", output)

    def test_dependency_resume_keeps_confirmed_preparation(self):
        _, owner = self.failed_metadata()
        self.body.write_text("Title: Task\n\nCorrection.")
        self.prepare(owner)
        resumed = self.resume(owner)
        head = self.empty_commit()
        self.push(head, owner=resumed)
        self.assertEqual((len(self.patches()), self.ticket().state), (1, "landing_check"))
