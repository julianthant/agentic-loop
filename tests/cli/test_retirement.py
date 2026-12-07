from unittest.mock import patch

from tests.cli.test_advise import AdviseCase
from tests.cli.test_review import SHA, CommandCase


class ReviewerRetirementTest(CommandCase):
    def test_a_settled_reviewer_keeps_its_row_and_questions_until_replaced(self):
        self.assertEqual(self.invoke("review", SHA)[0], 0)
        del self.tracking.writes[:]

        def closed(group, verb, *_args):
            return {"worker": {"state": "ready"}} if verb == "worker-show" else {"terminal": {"connected": False}}

        with patch.object(self.orca, "call", closed):
            code, output = self.invoke("review", SHA)
        self.assertEqual(code, 0, output)
        self.assertEqual([(body["role"], body["action"]) for body in self.tracking.writes
                          if body["role"] == "reviewer"], [("reviewer", "replace")])
        row = self.tracking.lease("reviewer")
        self.assertEqual((row["session"]["dispatch"], row["restarts"]), ("ctx_reviewer2", 1))


class AdvisorRetirementTest(AdviseCase):
    def test_an_advisor_replacement_keeps_the_row_and_its_pending_delivery(self):
        self.ask("first")
        old = dict(self.tracking.lease("advisor")["session"])
        self.tracking.lease("advisor")["updated_at"] = 0
        del self.tracking.writes[:]
        self.assertEqual(self.ask("second")[0], 0)
        self.assertEqual([body["action"] for body in self.tracking.writes if body["role"] == "advisor"],
                         ["replace"])
        row = self.tracking.lease("advisor")
        self.assertNotEqual(row["session"]["dispatch"], old["dispatch"])
        self.assertEqual(row["stage"], "Advising")

    def flaky_replace(self, *, commit_first):
        write, failed = self.tracking.write, []

        def once(body):
            if body["action"] == "replace" and not failed:
                failed.append(body)
                if commit_first:
                    write(body)
                raise ConnectionError("replace response lost")
            return write(body)
        return patch.object(self.tracking, "write", side_effect=once)

    def retry_after(self, *, commit_first):
        self.ask("first")
        self.tracking.lease("advisor")["updated_at"] = 0
        with self.flaky_replace(commit_first=commit_first):
            self.assertNotEqual(self.ask("second")[0], 0)
            code, output = self.ask("second")
        self.assertEqual(code, 0, output)
        self.assertEqual(len({start["request"] for start in self.orca.starts}), 2)
        row = self.tracking.lease("advisor")
        self.assertEqual((row["session"]["dispatch"], row["stage"]), ("ctx_reviewer2", "Advising"))
        self.assertNotIn("asked again", output)

    def test_a_replace_lost_before_commit_reuses_the_new_advisor_on_retry(self):
        self.retry_after(commit_first=False)

    def test_a_replace_committed_with_a_lost_response_finishes_on_retry(self):
        self.retry_after(commit_first=True)
