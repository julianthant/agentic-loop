import json
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase

from fleet import journal
from fleet.github.checkout import git
from fleet.loop.run.briefs import worker_brief
from fleet.loop.run.inputs import TicketInfo
from fleet.orca.fake import FakeOrca

from .support import REPO

NOW = datetime(2026, 12, 18, 14, 3, tzinfo=timezone.utc)
INFO = TicketInfo(1, "Keep a journal", "backend", "task/journal")


def commit(worktree, name, message):
    (worktree / name).write_text(message, encoding="utf-8")
    for args in (("add", name), ("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", message)):
        code, output = git(worktree, *args)
        assert not code, output


class ResumeBriefTest(TestCase):
    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.root, self.worktree = directory / "project", directory / "worktree"
        self.root.mkdir()
        self.worktree.mkdir()
        self.project = SimpleNamespace(root=self.root, repository=REPO, base_branch="main")
        self.progress = self.root / "roadmap/tickets/1/progress.md"
        for number in range(journal.BRIEF_LINES + 2):
            journal.append(self.progress, f"Coding: step {number}", now=NOW)

    def git_worktree(self, *, dirty):
        assert not git(self.worktree, "init", "-q", "-b", "task/journal")[0]
        commit(self.worktree, "base.txt", "base")
        assert not git(self.worktree, "update-ref", "refs/remotes/origin/main", "HEAD")[0]
        commit(self.worktree, "parser.py", "feat: parse the journal")
        if dirty:
            (self.worktree / "parser.py").write_text("changed", encoding="utf-8")

    def test_a_restarted_coder_reads_the_journal_tail_commits_and_worktree_state_before_progress(self):
        self.git_worktree(dirty=True)
        brief = worker_brief(self.project, INFO, restarted=True, worktree=self.worktree)
        pointer = brief.index(f"Keep your progress in {self.progress}")
        last = f"- 2026-12-18 14:03Z Coding: step {journal.BRIEF_LINES + 1}"
        self.assertLess(brief.index(last), pointer)
        self.assertNotIn("Coding: step 1\n", brief)
        self.assertIn("Coding: step 2\n", brief)
        self.assertLess(brief.index("feat: parse the journal"), pointer)
        self.assertNotIn(" base\n", brief)
        self.assertIn("The worktree has uncommitted changes", brief)

    def test_a_clean_worktree_says_so(self):
        self.git_worktree(dirty=False)
        brief = worker_brief(self.project, INFO, restarted=True, worktree=self.worktree)
        self.assertIn("The worktree has no uncommitted changes", brief)

    def test_a_fresh_coder_gets_no_journal(self):
        brief = worker_brief(self.project, INFO, restarted=False, worktree=self.worktree)
        self.assertNotIn("Coding: step", brief)

    def test_an_unreadable_worktree_does_not_stop_the_brief(self):
        brief = worker_brief(self.project, INFO, restarted=True, worktree=self.worktree / "missing")
        self.assertIn(f"Coding: step {journal.BRIEF_LINES + 1}", brief)
        self.assertIn("could not be read", brief)

    def test_a_paired_coder_reads_its_journal_and_git_state_on_its_own_host(self):
        orca = FakeOrca()
        remote = "/checkouts/paired/task/journal"
        orca.terminal_replies.append((0, json.dumps({
            "progress": "## Journal\n- 2026-12-18 14:03Z Coding: remote step\n",
            "log": [0, "abc1234 feat: remote commit\n"], "status": [0, " M parser.py\n"]})))
        brief = worker_brief(self.project, INFO, restarted=True, remote_worktree=remote, orca=orca)
        [argv] = [fields["argv"] for name, fields in orca.calls if name == "terminal_output"]
        self.assertIn(f"{remote}/roadmap/tickets/1/progress.md", argv)
        self.assertIn(remote, argv)
        self.assertIn("origin/main", argv)
        for text in ("- 2026-12-18 14:03Z Coding: remote step", "abc1234 feat: remote commit",
                     "The worktree has uncommitted changes"):
            self.assertLess(brief.index(text), brief.index("Keep your progress in"))

    def test_a_promoted_coder_reads_the_journal_and_branch_state_first(self):
        from fleet.cli.promote import promotion_brief

        self.git_worktree(dirty=False)
        project = SimpleNamespace(repository=REPO, root=self.worktree)
        brief = promotion_brief(project, INFO, progress=self.progress, base_branch="main")
        pointer = brief.index("progress.md and the full Diagnosis history")
        self.assertLess(brief.index(f"Coding: step {journal.BRIEF_LINES + 1}"), pointer)
        self.assertLess(brief.index("feat: parse the journal"), pointer)
        self.assertLess(brief.index("The worktree has no uncommitted changes"), pointer)
