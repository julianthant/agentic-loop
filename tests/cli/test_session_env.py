import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fleet.cli import main, review
from fleet.loop.run.actions import Project
from fleet.loop.run.briefs import worker_brief
from fleet.loop.run.inputs import TicketInfo
from fleet.orca.worker_environment import lease_environment, write_environment
from fleet.store import LeaseSession, open_project
from fleet.store.accounts import AccountsStore

REPO = "example-org/example-app"
ROOT = Path("/checkouts/app")
DB = ROOT / "roadmap" / "project.sqlite3"
SHA = "a" * 40


class SessionEnvironmentTest(unittest.TestCase):
    def setUp(self):
        self.directory = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(self.directory)
        self.db = self.root / "roadmap" / "project.sqlite3"
        self.db.parent.mkdir()
        self.accounts = AccountsStore(Path(self.directory) / "accounts.sqlite3")

    def bind(self, role):
        session = LeaseSession(f"ctx_{role}", "pane-" + role, "mac", "", "codex/gpt/medium", "normal")
        with open_project(self.db) as store:
            store.open_lease(7, role, repository=REPO, stage="Coding", session=session)
        values = lease_environment(REPO, 7, role, self.db) | {"FLEET_DISPATCH_ID": f"ctx_{role}"}
        write_environment(self.accounts, "pane-" + role, values)

    def parsed(self, role, verb, module, function, *argv):
        seen = []
        with patch.dict(os.environ, {"ORCA_TERMINAL_HANDLE": "pane-" + role, "FLEET_CONFIG_DIR": self.directory,
                                     "FLEET_DISPATCH_ID": "wrong-typed-id"}, clear=True), \
                patch(f"fleet.cli.{module}.{function}", lambda args, *rest: seen.append(args) or 0):
            self.assertEqual(main([*verb, *argv]), 0)
        return seen[0]

    def test_a_loop_started_coder_runs_every_session_verb_without_arguments(self):
        info = TicketInfo(7, "Title", "backend", "task/7")
        self.bind("coder")
        brief = worker_brief(Project(REPO, ROOT, DB, "main", {}), info, restarted=False)
        self.assertIn("Run `fleet` commands directly", brief)
        self.assertIn("Run task tests, typecheck and lint in GitHub task CI only.", brief)
        self.assertNotIn("<your Dispatch ID>", brief)
        lease = self.parsed("coder", ["lease", "update"], "lease", "update")
        self.assertEqual((lease.db, lease.issue, lease.role), (self.db, 7, "coder"))
        track = self.parsed("coder", ["track"], "track", "run", "--state", "Coding", "--step", "Writing")
        self.assertEqual((track.repo, track.issue, track.role), (REPO, 7, "coder"))
        self.assertEqual(self.parsed("coder", ["watch"], "watch", "run", "ci", SHA).repo, REPO)
        reviewing = self.parsed("coder", ["review"], "review", "run", SHA)
        self.assertEqual((reviewing.repo, reviewing.issue, reviewing.db), (REPO, 7, str(self.db)))
        finish = self.parsed("coder", ["finish"], "finish", "run")
        self.assertEqual((finish.repo, finish.issue), (REPO, 7))
        self.assertEqual(self.parsed("coder", ["ask"], "ask", "run", "Which?").issue, 7)
        handoff = self.parsed("coder", ["handoff"], "start", "guarded", "--file", "h.md")
        self.assertEqual((handoff.issue, handoff.role, handoff.dispatch, handoff.project), (7, "coder", "ctx_coder", self.root))

    def test_the_coder_brief_starts_the_pr_body_with_the_title_line(self):
        info = TicketInfo(7, "Title", "backend", "task/7")
        brief = worker_brief(Project(REPO, ROOT, DB, "main", {}), info, restarted=False)
        self.assertIn("Its first line is `Title: <Area>: <what the operator gets>`", brief)

    def test_a_released_reviewer_can_only_read_its_receipt_without_exporting_the_binding(self):
        self.bind("reviewer")
        with open_project(self.db) as store:
            [lease] = store.list_leases()
            store.delete_lease(7, "reviewer", session=lease.session)
        env = {"ORCA_TERMINAL_HANDLE": "pane-reviewer", "FLEET_CONFIG_DIR": self.directory}
        with (patch.dict(os.environ, env, clear=True),
              patch("fleet.cli.verdict.api", return_value={"url": "https://github.test/c/1"}) as api):
            self.assertEqual(main(["verdict", "PUSH", "--body-file", "unused.md"]), 0)
            api.assert_called_once_with("leases", {"action": "verdict_receipt", "role": "reviewer",
                                                   "dispatch": "ctx_reviewer", "terminal": "pane-reviewer"},
                                        repo=REPO, number=7)
            self.assertNotIn("FLEET_DISPATCH_ID", os.environ)

    def test_a_reviewer_gets_its_own_role_and_the_same_project(self):
        self.bind("coder")
        self.bind("reviewer")
        self.assertIn("Run `fleet` commands directly", review.brief(REPO, 7, SHA, str(DB)))
        lease = self.parsed("reviewer", ["lease", "update"], "lease", "update")
        self.assertEqual((lease.db, lease.issue, lease.role), (self.db, 7, "reviewer"))
        verdict = self.parsed("reviewer", ["verdict"], "verdict", "run", "PUSH", "--body-file", "f.md")
        self.assertEqual((verdict.repo, verdict.issue), (REPO, 7))
        handoff = self.parsed("reviewer", ["handoff"], "start", "guarded", "--file", "h.md")
        self.assertEqual((handoff.role, handoff.dispatch, handoff.project), ("reviewer", "ctx_reviewer", self.root))


if __name__ == "__main__":
    unittest.main()
