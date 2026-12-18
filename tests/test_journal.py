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

    def test_handback_markers_record_deduplicate_and_parse_only_valid_journal_lines(self):
        first_sha, second_sha = "a" * 40, "b" * 40
        at_first = datetime(2026, 12, 18, 14, 3, 10, tzinfo=timezone.utc)
        at_retry = datetime(2026, 12, 18, 14, 3, 40, tzinfo=timezone.utc)
        at_second = datetime(2026, 12, 18, 15, 30, 5, tzinfo=timezone.utc)
        self.path.parent.mkdir(parents=True)
        self.path.write_text(
            f"- 2026-12-18 14:00:00Z Done (pushed): {'9' * 40}\n\n## Ruling map\n- Acceptance 1: {first_sha}\n",
            encoding="utf-8",
        )
        self.assertIsNone(journal.last_handback(self.path.read_text(encoding="utf-8")))
        self.assertTrue(journal.record_handback(self.path, first_sha, now=at_first))
        self.assertFalse(journal.record_handback(self.path, first_sha, now=at_retry))
        text = self.path.read_text(encoding="utf-8")
        self.assertEqual(journal.handbacks(text), [(at_first.timestamp(), first_sha)])
        self.assertEqual(journal.last_handback(text), (at_first.timestamp(), first_sha))
        self.assertTrue(journal.append(self.path, f"Done (pushed): {'c' * 40}", now=LATER))
        self.assertEqual(journal.last_handback(self.path.read_text(encoding="utf-8")),
                         (at_first.timestamp(), first_sha))
        self.assertTrue(journal.record_handback(self.path, second_sha, now=at_second))
        self.assertEqual(journal.last_handback(self.path.read_text(encoding="utf-8")),
                         (at_second.timestamp(), second_sha))
        with self.assertRaises(ValueError):
            journal.record_handback(self.path, "abc123", now=at_second)

    def test_handback_parser_ignores_corrupt_dates_and_short_shas(self):
        text = (
            "## Journal\n\n"
            f"- 2026-02-30 10:00:00Z Done (pushed): {'a' * 40}\n"
            "- 2026-12-18 10:00:00Z Done (pushed): deadbeef12\n"
            f"- 2026-12-18 10:00Z Done (pushed): {'a' * 40}\n"
        )
        self.assertEqual(journal.handbacks(text), [])
        self.assertIsNone(journal.last_handback(text))

    def test_ruling_since_covers_creation_updates_exact_boundary_and_missing_timestamps(self):
        since = datetime(2026, 12, 18, 14, 3, 10, tzinfo=timezone.utc).timestamp()
        self.assertTrue(journal.ruling_since({"body": "Ruling: no stamp"}, None))
        self.assertFalse(journal.ruling_since({"created_at": "2026-12-18T14:03:09Z"}, since))
        self.assertTrue(journal.ruling_since({"created_at": "2026-12-18T14:03:10Z"}, since))
        self.assertTrue(journal.ruling_since({"created_at": "2026-12-18T14:03:11Z"}, since))
        self.assertTrue(journal.ruling_since(
            {"created_at": "2026-12-18T14:00:00Z", "updated_at": "2026-12-18T14:03:10Z"}, since))
        self.assertFalse(journal.ruling_since(
            {"created_at": "2026-12-18T14:00:00Z", "updated_at": "2026-12-18T14:03:09Z"}, since))
        self.assertTrue(journal.ruling_since({}, since))
        self.assertTrue(journal.ruling_since(
            {"created_at": "2026-12-18T14:00:00Z", "updated_at": "not-a-time"}, since))
