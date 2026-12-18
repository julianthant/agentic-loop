import unittest
from datetime import datetime, timezone

from fleet import journal
from tests.cli import test_controls as controls
from tests.cli.test_handoff import HandoffTest

NOW = datetime(2026, 12, 18, 14, 3, tzinfo=timezone.utc)


class JournalHandoffTest(unittest.TestCase):
    setUp = controls.ControlsTest.setUp
    allow_successor = controls.ControlsTest.allow_successor
    orca_at = controls.ControlsTest.orca_at
    read_usage = controls.ControlsTest.read_usage
    fleet = controls.ControlsTest.fleet
    leases = controls.ControlsTest.leases
    live_workers = controls.ControlsTest.live_workers
    starts = controls.ControlsTest.starts
    coder = HandoffTest.coder

    def ticket(self, name):
        return self.root / "roadmap" / "tickets" / "7" / name

    def test_a_coder_hands_off_without_a_file_and_the_successor_reads_the_journal(self):
        self.allow_successor()
        before = self.coder()
        journal.append(self.ticket("progress.md"), "Coding: ruled out the cache, trying the index", now=NOW)
        stale = self.ticket("handoff-coder.md")
        stale.write_text("an older round's write-up\n", encoding="utf-8")

        code, _, err = self.fleet("handoff", "--issue", "7", "--role", "coder", "--dispatch", "ctx_1")

        self.assertEqual((code, err), (0, ""))
        [lease] = self.leases()
        self.assertNotEqual(lease.session.dispatch, before.session.dispatch)
        brief = self.starts()[-1]["brief"]
        entry = "- 2026-12-18 14:03Z Coding: ruled out the cache, trying the index"
        self.assertIn(entry, brief)
        self.assertLess(brief.index(entry), brief.index(f"Keep your progress in {self.ticket('progress.md')}"))
        self.assertFalse(stale.exists())

    def test_a_reviewer_still_needs_a_file(self):
        code, _, err = self.fleet("handoff", "--issue", "7", "--role", "reviewer", "--dispatch", "ctx_1")
        self.assertNotEqual(code, 0)
        self.assertIn("--file", err)
