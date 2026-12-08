from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from fleet.store import LeaseSession, custody, open_project


class CustodyStoreTest(TestCase):
    def setUp(self):
        self.database = Path(self.enterContext(TemporaryDirectory())) / "project.sqlite3"
        self.store = self.enterContext(open_project(self.database))
        self.owners = {issue: self.lease(issue) for issue in (1, 2, 3)}

    def lease(self, issue):
        owner = {"dispatch": f"ctx_{issue}", "terminal": f"pane-{issue}"}
        session = LeaseSession(**owner, host="mac", account="", route="agent/model/effort", tier="normal")
        self.store.open_lease(issue, "coder", repository="team/project", stage="Coding", session=session)
        return owner

    def take(self, issue):
        return custody.take(self.store, "window", issue, **self.owners[issue])

    def release(self, issue):
        custody.release(self.store, "window", issue, **self.owners[issue])

    def line(self):
        listed = custody.listing(self.store, "window")
        return listed["holder"] and listed["holder"]["issue"], [row["issue"] for row in listed["queue"]]

    def test_takes_queue_in_arrival_order_and_repeat_safely(self):
        self.assertEqual(self.take(2), {"granted": True, "holder": 2, "position": 0})
        self.assertEqual(self.take(3), {"granted": False, "holder": 2, "position": 1})
        self.assertEqual(self.take(1), {"granted": False, "holder": 2, "position": 2})
        self.assertEqual(self.take(3)["position"], 1)
        self.assertTrue(self.take(2)["granted"])
        self.assertEqual(self.line(), (2, [3, 1]))

    def test_double_release_passes_the_resource_once(self):
        for issue in (1, 2, 3):
            self.take(issue)
        self.release(1)
        self.release(1)
        self.assertEqual(self.line(), (2, [3]))

    def test_release_by_a_non_holder_is_refused(self):
        self.take(1)
        self.take(2)
        for issue in (2, 3):
            with self.subTest(issue=issue), self.assertRaises(custody.NotHolder):
                self.release(issue)
        self.assertEqual(self.line(), (1, [2]))

    def test_ending_a_coder_lease_frees_and_leaves_the_queue(self):
        for issue in (1, 2, 3):
            self.take(issue)
        self.store.delete_lease(2, "coder")
        self.assertEqual(self.line(), (1, [3]))
        self.store.delete_lease(1, "coder")
        self.assertEqual(self.line(), (3, []))

    def test_reorder_moves_named_waiters_first_without_displacing_the_holder(self):
        self.owners[4] = self.lease(4)
        for issue in (1, 2, 3, 4):
            self.take(issue)
        custody.reorder(self.store, "window", [4, 1])
        self.assertEqual(self.line(), (1, [4, 2, 3]))
        self.release(1)
        self.assertEqual(self.line(), (4, [2, 3]))

    def test_reorder_refuses_a_ticket_outside_the_line_and_changes_nothing(self):
        for issue in (1, 2):
            self.take(issue)
        with self.assertRaises(custody.NotHolder):
            custody.reorder(self.store, "window", [2, 3])
        self.assertEqual(self.line(), (1, [2]))

    def test_forced_release_frees_only_the_holder_and_repeats_safely(self):
        for issue in (1, 2, 3):
            self.take(issue)
        with self.assertRaises(custody.NotHolder):
            custody.force_release(self.store, "window", 2)
        custody.force_release(self.store, "window", 1)
        custody.force_release(self.store, "window", 1)
        self.assertEqual(self.line(), (2, [3]))
