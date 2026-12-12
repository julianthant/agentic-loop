import os
from unittest.mock import patch

from fleet.config.machine import load_machine

from .support import REPO
from .test_review_rounds import ReviewCase
from .test_rounds import SHA, run


def disable_ci_gate(case):
    (case.dir / "config.toml").write_text(f'[repos."{REPO}"]\nci_gate = false\n')
    case.enterContext(patch.dict(os.environ, {"FLEET_CONFIG_DIR": str(case.dir)}))
    case.loop.machine["repos"] = load_machine()["repos"]


class ReviewOnPushTest(ReviewCase):
    def test_done_admits_exact_head_and_red_ci_does_not_replace_ui_review(self):
        disable_ci_gate(self)
        self.tracking.rows[0]["body"] = "Tier: normal\nKind: ui\nBranch: `task/a`"
        self.runs(run())
        self.push()
        self.assertEqual((self.ticket().state, self.ticket().head_sha), ("ci_green", SHA))
        for _ in range(3):
            self.check()
        self.assertEqual(self.reviewer().commit, SHA)
        self.assertTrue(self.verdict("FIX")["accepted"])
        for _ in range(3):
            self.check()
        self.assertEqual((self.ticket().ci_rounds, self.ticket().fix_rounds), (0, 1))
        self.assertEqual((len(self.coders()), self.reports), (1, []))
