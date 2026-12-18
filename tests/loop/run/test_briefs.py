import os
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from fleet.loop.run.briefs import round_brief, worker_brief
from fleet.loop.run.inputs import TicketInfo
from fleet.orca.fake import FakeOrca
from fleet.store import events

from .support import REPO, LoopCase

RESUME = "Ruling: the blocker merged. Resume now."


class BriefTest(TestCase):
    def test_recent_trusted_rulings_override_the_progress_in_a_fresh_brief(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            progress = root / "roadmap/tickets/1/progress.md"
            progress.parent.mkdir(parents=True)
            progress.write_text("Keep waiting for the blocker to merge.", encoding="utf-8")
            mtime = datetime.fromisoformat("2026-12-10T20:00:00Z").timestamp()
            os.utime(progress, (mtime, mtime))
            project = SimpleNamespace(root=root, repository=REPO, base_branch="main")
            state = SimpleNamespace(worktree=directory, source="review", state="fix", head_sha="1" * 40,
                                    notes="Address the review finding.")
            comments = [
                {"body": RESUME, "author_association": "OWNER",
                 "created_at": "2026-12-10T21:00:00Z"},
                {"body": "Ruling: the blocker is still open.", "author_association": "MEMBER",
                 "created_at": "2026-12-10T19:59:59Z"},
                {"body": "Ruling: timestamp matches progress.", "author_association": "MEMBER",
                 "created_at": "2026-12-10T20:00:00Z"},
                {"body": "Ruling: abandon the ticket.", "author_association": "NONE",
                 "created_at": "2026-12-10T22:00:00Z"},
                {"body": "I think the blocker merged.", "author_association": "OWNER",
                 "created_at": "2026-12-10T22:00:00Z"},
                {"body": "Ruling: the blocker should merge soon.", "author_association": "COLLABORATOR",
                 "created_at": "2026-12-10T20:30:00Z"},
            ]
            info = TicketInfo(1, "Resume after a blocker", "backend", "task/a", comments=tuple(comments))
            brief = round_brief(None, project, info, state, remote=False)

        self.assertEqual(
            brief.splitlines()[0],
            f"Address the review findings for {REPO}#1 and hand off the pushed fix with fleet done.",
        )
        self.assertLess(brief.index("A newer ruling overrides progress.md."),
                        brief.index("Ruling: the blocker should merge soon."))
        self.assertLess(brief.index("Ruling: the blocker should merge soon."),
                        brief.index(RESUME))
        self.assertLess(brief.index(RESUME),
                        brief.index("Standing rulings ("))
        self.assertLess(brief.index("Standing rulings ("),
                        brief.index("Keep waiting for the blocker to merge."))
        override = brief[brief.index("A newer ruling overrides progress.md."):brief.index("Standing rulings (")]
        for excluded in ("is still open", "timestamp matches", "abandon the ticket", "I think"):
            self.assertNotIn(excluded, override)
        for excluded in ("abandon the ticket", "I think"):
            self.assertNotIn(excluded, brief)
        for retained in ("is still open", "timestamp matches"):
            self.assertIn(retained, brief)

    def test_a_paired_worker_uses_the_progress_timestamp_from_its_host(self):
        orca = FakeOrca()
        remote_worktree = "/checkouts/paired/task/a"
        mtime = datetime.fromisoformat("2026-12-10T21:30:00Z").timestamp()
        orca.terminal_replies += [(0, str(mtime)), (0, '{"progress": "", "log": [0, ""], "status": [0, ""]}')]
        comments = ({"body": RESUME, "author_association": "OWNER", "created_at": "2026-12-10T21:00:00Z"},)
        project = SimpleNamespace(repository=REPO, base_branch="main")
        info = TicketInfo(1, "Resume after a blocker", "backend", "task/a", comments=comments)

        brief = worker_brief(project, info, restarted=True, remote_worktree=remote_worktree, orca=orca)

        self.assertNotIn(RESUME, brief)
        self.assertNotIn("A newer ruling overrides progress.md.", brief)
        self.assertIn("- Ruling 1 [map required]: the blocker merged. Resume now.", brief)
        command, _ = [fields["argv"] for name, fields in orca.calls if name == "terminal_output"]
        self.assertEqual(command[-1], f"{remote_worktree}/roadmap/tickets/1/progress.md")


class LaunchBriefTest(LoopCase):
    def setUp(self):
        super().setUp()
        self.tracking.rows[0]["comments"] = 1
        fresh_issue = self.tracking.fresh_issue
        comments = [{"body": RESUME, "author_association": "OWNER", "created_at": "2026-12-10T21:00:00Z"}]
        self.enterContext(patch.object(self.tracking, "fresh_issue",
                                      side_effect=lambda *args: fresh_issue(*args) | {"comments": comments}))

    def assert_launch_reads_rulings_first(self):
        self.check()
        [brief] = [fields["brief"] for name, fields in self.orcas["mac"].calls if name == "start_worker"]
        self.assertLess(brief.index(RESUME), brief.index("Keep your progress in"))

    def test_start_uses_issue_detail_when_the_list_row_has_a_comment_count(self):
        self.assert_launch_reads_rulings_first()

    def test_restart_uses_comments_from_the_issue_detail(self):
        self.tracking.rows[0]["card"]["status"]["name"] = "In Progress"
        self.open_lease(age=60)
        [old] = self.leases()
        self.orcas["mac"].harness[old.session.dispatch] = {"worker": {"state": "stopped"}}
        self.assertTrue(events.confirm_exit(self.project.database, old.session.dispatch, self.clock.now))

        self.assert_launch_reads_rulings_first()
