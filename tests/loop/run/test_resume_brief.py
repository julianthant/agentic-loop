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
    for args in (("add", name), ("-c", "user.name=t", "-c", "user.email=t", "commit", "-qm", message)):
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

    def test_fresh_and_resumed_briefs_summarize_standing_rulings_and_unknown_acceptance_without_prose_inference(self):
        self.git_worktree(dirty=False)
        sha = git(self.worktree, "rev-parse", "HEAD")[1]
        body = (
            "Outcome: x\n"
            "Acceptance:\n"
            "- [x] First requirement\n"
            "- [ ] Second requirement\n"
            "- [ ] Third requirement\n"
        )
        comments = (
            {"body": "Ruling: keep the older behavior", "author_association": "OWNER",
             "created_at": "2026-12-18T13:00:00Z"},
            {"body": "Ruling: ignore untrusted", "author_association": "NONE",
             "created_at": "2026-12-18T15:00:00Z"},
            {"body": "Ruling: add boundary test", "author_association": "MEMBER",
             "created_at": "2026-12-18T14:30:00Z"},
        )
        info = TicketInfo(1, "Keep a journal", "backend", "task/journal", comments=comments, body=body)
        self.progress.write_text(
            "All acceptance criteria passed and are complete.\n"
            "## Ruling map\n"
            f"- Acceptance 1: {sha}\n"
            "- Acceptance 2: passed\n"
            "- Acceptance 3: https://github.test/team/app/issues/1#issuecomment-9\n",
            encoding="utf-8",
        )
        journal.record_handback(self.progress, sha, now=datetime(2026, 12, 18, 14, 0, 0, tzinfo=timezone.utc))

        for restarted in (False, True):
            with self.subTest(restarted=restarted):
                brief = worker_brief(self.project, info, restarted=restarted, worktree=self.worktree)
                pointer = brief.index(f"Keep your progress in {self.progress}")
                self.assertLess(brief.index("Standing rulings (2; 1 unmapped since last handback):"), pointer)
                self.assertIn("- Ruling 1 [before last handback]: keep the older behavior", brief)
                self.assertIn("- Ruling 2 [map required]: add boundary test", brief)
                self.assertNotIn("ignore untrusted", brief)
                self.assertLess(brief.index("Acceptance status (2 of 3 mapped in ## Ruling map; 1 unknown):"), pointer)
                self.assertIn(f"- Acceptance 1 [mapped: {sha[:10]}]: First requirement", brief)
                self.assertIn("- Acceptance 2 [unknown: unmapped]: Second requirement", brief)
                self.assertIn("- Acceptance 3 [mapped: link]: Third requirement", brief)

    def test_acceptance_status_never_infers_passed_from_prose_or_unverified_commits(self):
        body = "Acceptance:\n- [x] Checked in body\n- [ ] Off-branch commit\n"
        info = TicketInfo(1, "Keep a journal", "backend", "task/journal", body=body)
        self.git_worktree(dirty=False)
        self.progress.write_text(
            "Checked in body passed!\n## Ruling map\n"
            "- Acceptance 1: done\n"
            f"- Acceptance 2: {'f' * 40}\n",
            encoding="utf-8",
        )
        brief = worker_brief(self.project, info, restarted=False, worktree=self.worktree)
        self.assertIn("Acceptance status (0 of 2 mapped in ## Ruling map; 2 unknown):", brief)
        self.assertIn("- Acceptance 1 [unknown: unmapped]: Checked in body", brief)
        self.assertIn("- Acceptance 2 [unknown: commit not on branch]: Off-branch commit", brief)

        unreadable = worker_brief(self.project, info, restarted=True, worktree=self.worktree / "missing")
        self.assertIn("- Acceptance 2 [unknown: unverified commit]: Off-branch commit", unreadable)

        empty = TicketInfo(1, "No list", "backend", "task/journal", body="Outcome: x\n")
        self.assertIn("Acceptance status: unknown (no Acceptance: items listed in issue body).",
                      worker_brief(self.project, empty, restarted=False, worktree=self.worktree))

    def test_paired_briefs_verify_remote_commits_and_leave_unread_progress_unknown(self):
        sha = "a" * 40
        body = "Acceptance:\n- [ ] Remote item\n- [ ] Missing item\n"
        comments = ({"body": "Ruling: remote rule", "author_association": "OWNER",
                     "created_at": "2026-12-18T14:00:00Z"},)
        info = TicketInfo(1, "Keep a journal", "backend", "task/journal", comments=comments, body=body)
        remote = "/checkouts/paired/task/journal"

        orca = FakeOrca()
        orca.terminal_replies += [
            (0, str(datetime(2026, 12, 18, 15, 0, 0, tzinfo=timezone.utc).timestamp())),
            (0, json.dumps({
                "progress": f"## Ruling map\n- Acceptance 1: {sha}\n- Ruling 1: {sha}\n",
                "log": [0, ""], "status": [0, ""], "verified_commits": [sha],
            })),
        ]
        restarted = worker_brief(self.project, info, restarted=True, remote_worktree=remote, orca=orca)
        self.assertIn(f"- Acceptance 1 [mapped: {sha[:10]}]: Remote item", restarted)
        self.assertIn("- Acceptance 2 [unknown: unmapped]: Missing item", restarted)
        self.assertIn(f"- Ruling 1 [mapped: {sha[:10]}]: remote rule", restarted)

        fresh_orca = FakeOrca()
        fresh_info = TicketInfo(1, "Keep a journal", "backend", "task/journal", body=body)
        fresh = worker_brief(self.project, fresh_info, restarted=False, remote_worktree=remote, orca=fresh_orca)
        self.assertEqual([name for name, _ in fresh_orca.calls if name == "terminal_output"], [])
        self.assertIn("progress.md not read", fresh)
        self.assertIn("- Acceptance 1 [unknown]: Remote item", fresh)

    def test_a_promoted_coder_summarizes_standing_rulings_and_acceptance_status(self):
        from fleet.cli.promote import promotion_brief

        self.git_worktree(dirty=False)
        sha = git(self.worktree, "rev-parse", "HEAD")[1]
        body = "Acceptance:\n- [ ] Ship the fix\n"
        comments = (
            {"body": "Ruling: keep old constraint", "author_association": "OWNER",
             "created_at": "2026-12-18T13:00:00Z"},
            {"body": "Ruling: verify boundary", "author_association": "OWNER",
             "created_at": "2026-12-18T14:30:00Z"},
        )
        info = TicketInfo(1, "Keep a journal", "backend", "task/journal", comments=comments, body=body)
        self.progress.write_text(f"## Ruling map\n- Acceptance 1: {sha}\n", encoding="utf-8")
        journal.record_handback(self.progress, sha, now=datetime(2026, 12, 18, 14, 0, 0, tzinfo=timezone.utc))
        project = SimpleNamespace(repository=REPO, root=self.worktree)
        brief = promotion_brief(project, info, progress=self.progress, base_branch="main")
        pointer = brief.index("progress.md and the full Diagnosis history")
        self.assertLess(brief.index("- Ruling 1 [before last handback]: keep old constraint"), pointer)
        self.assertLess(brief.index("- Ruling 2 [map required]: verify boundary"), pointer)
        self.assertLess(brief.index("Acceptance status (1 of 1 mapped in ## Ruling map; pass status unknown):"), pointer)
        self.assertLess(brief.index(f"- Acceptance 1 [mapped: {sha[:10]}]: Ship the fix"), pointer)
