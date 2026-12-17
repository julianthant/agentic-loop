import json
import os
from unittest.mock import patch

from fleet.accounts.worker_limits import worker_id
from fleet.config import load_machine
from fleet.store import ticket_capacity

from .support import REPO
from .test_rounds import RoundCase


class ProjectHandoffsTest(RoundCase):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.dict(os.environ, {"FLEET_CONFIG_DIR": str(self.dir)}))
        (self.dir / "config.toml").write_text(
            'orca_route = ["codex"]\n[accounts]\nlocal_host = "mac"\n[accounts.acct-mac]\nagent = "codex"\nhosts = ["mac"]\n'
            '[limits.acct-mac]\nsessions = 5\n[tiers]\nnormal = ["codex/gpt-sol/medium"]\n')
        self.loop.read_machine = load_machine
        self.handoff = self.progress.with_name("handoff-coder.md")

    def limit(self, count, selected):
        ids = [worker_id(lease) for lease in self.leases() if lease.issue in selected]
        (self.dir / "worker-settings.json").write_text(json.dumps({
            "projects": {REPO: count}, "accounts": {}, "handoffs": [], "project_handoffs": ids,
        }))

    def test_saved_handoff_releases_the_slot_and_resumes_from_the_same_worktree(self):
        self.limit(0, [1])
        self.assertNotEqual(self.invoke("--project-handoff")[0], 0)
        self.assertEqual(len(self.leases()), 1)
        self.handoff.write_text("Continue from the saved changes.")
        code, message = self.invoke("--project-handoff")
        self.assertEqual(code, 0, message)
        self.assertEqual(self.ticket().blocked, ticket_capacity.WAITING)
        self.assertEqual(self.leases(), [])
        self.check()
        self.assertEqual(self.starts(), [])
        self.limit(1, [])
        for _ in range(3):
            self.check()
        self.assertEqual(len(self.starts()), 1)
        self.assertIn("handoff-coder.md", self.starts()[0]["brief"])
        self.assertEqual(self.starts()[0]["worktree"], str(self.worktree))
        self.assertIsNone(self.ticket().blocked)
        self.assertEqual(self.ticket().resume_rounds, 0)

    def test_cancelled_selection_cannot_park_a_worker(self):
        self.limit(0, [1])
        self.handoff.write_text("Ready for handoff.")
        self.limit(1, [])
        self.assertNotEqual(self.invoke("--project-handoff")[0], 0)
        self.assertEqual(len(self.leases()), 1)
