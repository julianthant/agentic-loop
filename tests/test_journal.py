from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from fleet import journal

NOW = datetime(2026, 12, 18, 14, 3, tzinfo=timezone.utc)
LATER = datetime(2026, 12, 18, 15, 30, tzinfo=timezone.utc)


class JournalTest(TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / "roadmap/tickets/7/progress.md"

    def test_the_first_entry_creates_the_file_and_its_journal_section(self):
        self.assertTrue(journal.append(self.path, "Coding: writing the parser", now=NOW))
        self.assertEqual(self.path.read_text(encoding="utf-8"),
                         "## Journal\n\n- 2026-12-18 14:03Z Coding: writing the parser\n")

    def test_entries_append_below_existing_notes_without_rewriting_them(self):
        self.path.parent.mkdir(parents=True)
        notes = "# Progress\n\nPushed 1234567.\nNext: fix CI"
        self.path.write_text(notes, encoding="utf-8")
        journal.append(self.path, "Coding: first", now=NOW)
        journal.append(self.path, "CI running: second", now=LATER)
        text = self.path.read_text(encoding="utf-8")
        self.assertTrue(text.startswith(notes + "\n"))
        self.assertEqual(journal.entries(text), ["- 2026-12-18 14:03Z Coding: first",
                                                 "- 2026-12-18 15:30Z CI running: second"])

    def test_repeating_the_last_entry_writes_nothing(self):
        journal.append(self.path, "Coding: same step", now=NOW)
        before = self.path.read_text(encoding="utf-8")
        self.assertFalse(journal.append(self.path, "Coding:  same\nstep", now=LATER))
        self.assertEqual(self.path.read_text(encoding="utf-8"), before)

    def test_a_section_after_the_journal_keeps_its_lines_and_new_entries_stay_in_the_journal(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text("## Journal\n\n- 2026-12-18 13:00Z Coding: old\n\n## Pushed\n\nabc\n", encoding="utf-8")
        journal.append(self.path, "Coding: new", now=NOW)
        self.assertEqual(self.path.read_text(encoding="utf-8"),
                         "## Journal\n\n- 2026-12-18 13:00Z Coding: old\n- 2026-12-18 14:03Z Coding: new\n"
                         "\n## Pushed\n\nabc\n")

    def test_entries_read_only_the_journal_section(self):
        text = "- not journal\n## Journal\n- 2026-12-18 13:00Z one\ntext\n- 2026-12-18 13:01Z two\n## Next\n- step\n"
        self.assertEqual(journal.entries(text), ["- 2026-12-18 13:00Z one", "- 2026-12-18 13:01Z two"])
        self.assertEqual(journal.entries("no journal"), [])

    def test_the_brief_tail_is_named_in_one_constant(self):
        for number in range(journal.BRIEF_LINES + 3):
            journal.append(self.path, f"Coding: step {number}", now=NOW)
        tail = journal.tail(self.path.read_text(encoding="utf-8"))
        self.assertEqual(len(tail), journal.BRIEF_LINES)
        self.assertTrue(tail[-1].endswith(f"step {journal.BRIEF_LINES + 2}"))
