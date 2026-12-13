from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from fleet.tracking.api import Project, Tracking
from fleet.tracking.api.batch import batch_of
from tests.tracking.api.test_api import FakePoller

LATER = [{"name": "later"}]


def comment(body, association="OWNER"):
    return {"body": body, "author_association": association}


class BatchOfTest(TestCase):
    def test_body_names_the_batch_ticket(self):
        for body in ("Batched into #3078.", "Batch ticket: #3078", "Held in batch #3078", "batch #3078"):
            with self.subTest(body=body):
                self.assertEqual(batch_of({"labels": LATER, "body": body}, []), 3078)

    def test_a_trusted_ruling_names_the_batch_and_the_newest_wins(self):
        row = {"labels": LATER, "body": "Batched into #3078."}
        comments = [comment("Ruling: held in batch #3090"), comment("Ruling: batched into #3096")]
        self.assertEqual(batch_of(row, comments), 3096)

    def test_untrusted_rulings_and_plain_comments_do_not_name_the_batch(self):
        row = {"labels": LATER, "body": ""}
        comments = [comment("Ruling: batch #3096", "CONTRIBUTOR"), comment("Note: batch #3097")]
        self.assertIsNone(batch_of(row, comments))

    def test_a_batch_number_in_a_serial_plan_is_not_a_batch_ticket(self):
        body = "Batch 1 of 100 in the serial plan for #2012 covers 3973 physical lines."
        self.assertIsNone(batch_of({"labels": LATER, "body": body}, []))

    def test_a_ticket_without_the_hold_label_has_no_batch(self):
        self.assertIsNone(batch_of({"labels": [], "body": "Batched into #3078."}, [comment("Ruling: batch #3096")]))


class HeldPoller(FakePoller):
    def __init__(self):
        super().__init__()
        self.reads = []

    def snapshot(self, repository):
        sources = super().snapshot(repository)
        issues = {7: {"number": 7, "body": "Batched into #3078.", "labels": LATER, "type": {"name": "Task"}},
                  8: {"number": 8, "body": "Batched into #3078.", "labels": [], "type": {"name": "Task"}},
                  9: {"number": 9, "body": "", "labels": LATER, "type": {"name": "Task"}}}
        sources["issues"] = sources["issues"] | {"data": issues}
        return sources

    def cached_comments(self, repository, number):
        self.reads.append(number)
        if number == 9:
            return [comment("Ruling: held in a temporary batch (#3078).")]
        return [comment("Ruling: batched into #3096")]


class IssueListBatchTest(TestCase):
    def test_held_rows_carry_their_batch_from_cached_comments(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        poller = HeldPoller()
        tracking = Tracking({"team/project": Project(directory / "project.sqlite3")}, poller,
                            accounts_database=directory / "accounts.sqlite3")
        rows = {row["number"]: row for row in tracking.read("issues", "team/project", None)["data"]}
        self.assertEqual(rows[7]["batch"], 3096)
        self.assertIsNone(rows[8]["batch"])
        self.assertEqual(rows[9]["batch"], 3078)
        self.assertEqual(poller.reads, [7, 9])
