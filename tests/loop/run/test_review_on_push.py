import os
from types import SimpleNamespace
from unittest.mock import patch

from fleet.config.machine import load_machine

from .support import REPO
from .test_landing import LandingCase
from .test_review_rounds import ReviewCase
from .test_rounds import SHA, run


def disable_ci_gate(case):
    (case.dir / "config.toml").write_text(f'[repos."{REPO}"]\nci_gate = false\n')
    case.enterContext(patch.dict(os.environ, {"FLEET_CONFIG_DIR": str(case.dir)}))
    case.loop.machine["repos"] = load_machine()["repos"]


class ReviewOnPushTest(ReviewCase):
    def test_disabling_gate_releases_a_pending_head_without_waiting_for_a_run(self):
        self.push()
        self.assertEqual(self.ticket().state, "ci_pending")
        disable_ci_gate(self)
        for _ in range(3):
            self.check()
        self.assertEqual(self.reviewer().commit, SHA)
        self.assertEqual(self.ticket().ci_rounds, 0)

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


class LandOnPushTest(LandingCase):
    def setUp(self):
        super().setUp()
        disable_ci_gate(self)

    def test_push_merges_base_and_requests_immediate_merge_even_with_red_checks(self):
        self.push(self.reviewed)
        for _ in range(3):
            self.check()
        self.assertEqual(self.reviewer().commit, self.reviewed)
        self.assertTrue(self.verdict("PUSH", self.reviewed)["accepted"])
        result = SimpleNamespace(returncode=0, stdout=b"[]", stderr=b"")
        with patch("fleet.github.landing.gh", return_value=result) as gh:
            for _ in range(6):
                self.check()
                if self.remote_sha() != self.reviewed:
                    self.runs(run(self.remote_sha()))
                if gh.called:
                    break
        head = self.remote_sha()
        self.command("merge-base", "--is-ancestor", self.base, head)
        self.command("merge-base", "--is-ancestor", self.reviewed, head)
        self.assertEqual([call.args[0][1] for call in gh.call_args_list], ["ready", "merge"])
        self.assertNotIn("--auto", gh.call_args.args[0])
        self.assertEqual(gh.call_args.args[0][-2:], ["--match-head-commit", head])
        self.assertEqual((self.ticket().ci_rounds, self.coders()), (0, []))

    def test_changed_conflict_resolution_requires_review_of_new_head_without_ci(self):
        self.conflict()
        self.allow_resolution()
        self.approve()
        head = self.resolve(change_task=True)
        for _ in range(3):
            self.check()
        self.assertEqual(self.reviewer().commit, head)
        self.assertEqual(self.ticket().ci_rounds, 0)

    def test_explicit_gate_still_runs_without_a_ci_run(self):
        self.tracking.rows[0]["body"] += "\nGate: copy proof\n"
        self.approve()
        for _ in range(3):
            self.check()
        [coder] = self.coders()
        self.assertIn(f"run the copy proof gate once on head {self.remote_sha()}", coder["brief"])
        self.assertEqual(self.ticket().ci_rounds, 0)
