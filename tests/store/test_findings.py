import tempfile
import unittest
from pathlib import Path

from fleet.store import open_project
from fleet.store.findings import blockers, check_counts, fix_blockers, listing

REPO = "team/project"
SHA = "a" * 40
FINDINGS = """Blocking findings:

1. `parser.py:42` accepts an empty route. Reject it before recording.
   Checkable: yes (test)
2. `docs/routes.md` still names the removed flag. Checkable: no
3. `cli.py:9` imports the store directly. Checkable: yes (guard: import rule)

Non-blocking findings:

1. A rename would read better. Checkable: yes (lint)

Post-merge checks:

1. Watch the first run.
"""


class BlockersTest(unittest.TestCase):
    def test_each_numbered_blocker_carries_its_tag_and_later_sections_are_left_out(self):
        self.assertEqual(blockers(FINDINGS), [
            ("yes", "test", "`parser.py:42` accepts an empty route. Reject it before recording."),
            ("no", "", "`docs/routes.md` still names the removed flag."),
            ("yes", "guard", "`cli.py:9` imports the store directly."),
        ])

    def test_findings_without_a_tag_are_listed_untagged(self):
        cases = {
            "The round head does not build.\n": [("untagged", "", "The round head does not build.")],
            "1. The lease is never renewed.\n2. The retry is unbounded. Checkable: no\n": [
                ("untagged", "", "The lease is never renewed."), ("no", "", "The retry is unbounded.")],
            "Non-blocking findings:\n1. A rename would read better.\n": [("untagged", "", "")],
        }
        for findings, expected in cases.items():
            with self.subTest(findings=findings):
                self.assertEqual(blockers(findings), expected)

    def test_a_yes_tag_names_its_check_or_is_unnamed(self):
        self.assertEqual(blockers("1. The count is wrong. Checkable: yes"), [("yes", "unnamed", "The count is wrong.")])
        self.assertEqual(blockers("1. Earlier it said Checkable: no (docs). Checkable: YES (Evidence script)"),
                         [("yes", "evidence script", "Earlier it said Checkable: no (docs).")])


class FixBlockersTest(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = self.enterContext(open_project(directory / "project.sqlite3"))

    def record(self, issue, sha, verdict, findings, at, repo=REPO, tier="normal"):
        with self.store._connection as connection:
            connection.execute(
                "INSERT INTO verdicts (repository, issue, sha, verdict, findings, recorded_at, tier, source) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 'review')", (repo, issue, sha, verdict, findings, at, tier))

    def test_only_fix_verdicts_of_the_repository_inside_the_window_are_read(self):
        self.record(7, SHA, "FIX", FINDINGS, 200, tier="hard")
        self.record(8, SHA, "FIX", "1. The retry is unbounded. Checkable: yes (test)", 300)
        self.record(9, SHA, "PUSH", "1. Nothing blocks. Checkable: yes (lint)", 300)
        self.record(10, SHA, "FIX", "1. Too old. Checkable: yes (lint)", 99)
        self.record(11, SHA, "FIX", "1. Another project. Checkable: yes (lint)", 300, repo="team/other")

        found = fix_blockers(self.store, REPO, 100)

        self.assertEqual([(blocker.issue, blocker.tier, blocker.checkable, blocker.check) for blocker in found],
                         [(7, "hard", "yes", "test"), (7, "hard", "no", ""), (7, "hard", "yes", "guard"),
                          (8, "normal", "yes", "test")])
        self.assertEqual(list(check_counts(found).items()), [("test", 2), ("guard", 1), ("no", 1)])

    def test_listing_shortens_the_sha_and_cuts_text_only_when_given_a_width(self):
        self.record(7, SHA, "FIX", "1. " + "long " * 100 + "Checkable: no", 200)
        found = fix_blockers(self.store, REPO, 100)

        [cut], [whole] = listing(found, 20), listing(found)

        self.assertEqual((cut["sha"], cut["text"], cut["checkable"]), ("a" * 7, "long long long long ", "no"))
        self.assertEqual(whole["text"], " ".join(["long"] * 100))


if __name__ == "__main__":
    unittest.main()
