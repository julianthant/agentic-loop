from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory
from unittest import TestCase

from fleet.github.checkout import git


class ChangelogTest(TestCase):
    def test_parallel_entries_merge_in_either_order(self):
        root = Path(self.enterContext(TemporaryDirectory()))

        def run_git(*args):
            code, output = git(root, *args)
            self.assertEqual(code, 0, output)

        run_git("init", "-b", "main")
        run_git("config", "user.name", "Fleet Tests")
        run_git("config", "user.email", "fleet@localhost")
        copyfile(Path(__file__).parents[1] / ".gitattributes", root / ".gitattributes")
        changelog = root / "CHANGELOG.md"
        section = "## Unreleased\n\n"
        changelog.write_text(section)
        run_git("add", ".gitattributes", "CHANGELOG.md")
        run_git("commit", "-m", "Start release notes")

        run_git("switch", "-c", "ticket")
        changelog.write_text(section + "- Ticket entry\n")
        run_git("commit", "-am", "Add ticket entry")
        run_git("switch", "main")
        changelog.write_text(section + "- Base entry\n")
        run_git("commit", "-am", "Add base entry")

        run_git("switch", "ticket")
        run_git("merge", "--no-edit", "main")
        self.assertCountEqual(changelog.read_text().splitlines(), [
            "## Unreleased", "", "- Ticket entry", "- Base entry",
        ])
