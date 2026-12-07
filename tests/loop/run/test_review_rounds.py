import io
import os
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import MagicMock, patch

from fleet.cli import main
from fleet.cli.track import api
from fleet.store import LeaseSession, open_project

from .support import MACHINE, REPO, ROUTE
from .test_rounds import SHA, RoundCase, run

OTHER = "codex/gpt-astra/medium"
STALE = "9" * 40
FINDING = "1. The retry drops the saved value."


class ReviewCase(RoundCase):
    def setUp(self):
        super().setUp()
        self.loop.machine = {**MACHINE, "tiers": {**MACHINE["tiers"], "normal": [ROUTE, OTHER]}}
        self.tracking.branch_heads = {"task/a": SHA}
        self.comment = self.enterContext(patch("fleet.github.client.GitHub.comment",
                                               return_value="https://github.test/c/verdict"))

    def green(self):
        self.push()
        self.runs(run(conclusion="success"))
        for _ in range(3):
            self.check()

    def reviewers(self):
        return [start for start in self.starts() if "Role: load the reviewer skill." in start["brief"]]

    def coders(self):
        return [start for start in self.starts() if "Role: load the worker skill." in start["brief"]]

    def reviewer(self):
        [lease] = [lease for lease in self.leases() if lease.role == "reviewer"]
        return lease

    def verdict(self, verdict, commit=SHA, lease=None):
        lease = lease or self.reviewer()
        with patch.dict(os.environ, {"FLEET_API_URL": self.url}):
            return api("leases", {"action": "verdict", "role": "reviewer", "dispatch": lease.session.dispatch,
                                  "terminal": lease.session.terminal, "verdict": verdict, "commit": commit,
                                  "findings": FINDING, "log": {"kind": "verdict_posted", "text": verdict}},
                       repo=REPO, number=1)

    def recorded(self):
        with open_project(self.project.database) as store:
            return store._connection.execute("SELECT sha, verdict, findings FROM verdicts").fetchall()


    def remote_verdict(self, verdict):
        lease = self.reviewer()
        findings = self.dir / "findings.md"
        findings.write_text(FINDING, encoding="utf-8")
        github = MagicMock()
        github.return_value.comment.return_value = "https://github.test/c/1"
        env = {"FLEET_REPO": REPO, "FLEET_ISSUE": "1", "FLEET_ROLE": "reviewer", "FLEET_API_URL": self.url,
               "FLEET_DB": "", "FLEET_DISPATCH_ID": lease.session.dispatch,
               "ORCA_TERMINAL_HANDLE": lease.session.terminal}
        output = io.StringIO()
        with (patch.dict(os.environ, env), patch("fleet.cli.verdict.GitHub", github),
              patch("fleet.cli.verdict.Orca") as orca, redirect_stdout(output), redirect_stderr(output)):
            code = main(["verdict", verdict, "--body-file", str(findings)])
        return code, output.getvalue(), github, orca


    def claim(self, owner=("ctx_old_1", "term_old_1"), request="fleet:coder-review", commit=SHA, action="claim"):
        body = {"commit": commit} if action == "claim" else {}
        with patch.dict(os.environ, {"FLEET_API_URL": self.url}):
            return api("leases", {"action": action, "role": "coder", "dispatch": owner[0], "terminal": owner[1],
                                  "request": request, **body}, repo=REPO, number=1)


class ReviewRoundsTest(ReviewCase):
    def test_green_head_starts_exactly_one_reviewer_on_another_model(self):
        self.green()
        self.check()
        [started] = self.reviewers()
        lease = self.reviewer()
        self.assertEqual((lease.commit, lease.session.route, lease.same_model_fallback), (SHA, OTHER, False))
        self.assertEqual(started["worktree"], str(self.worktree))
        self.assertIn(SHA, started["brief"])
        self.assertEqual((self.ticket().state, self.coders()), ("reviewing", []))

    def test_fix_starts_one_coder_round_carrying_the_findings(self):
        self.green()
        self.assertTrue(self.verdict("FIX")["accepted"])
        for _ in range(3):
            self.check()
        [started] = self.coders()
        self.assertIn(FINDING, started["brief"])
        self.assertIn("Resume the tests here", started["brief"])
        self.assertIn("Address the review findings", started["brief"])
        self.assertEqual(started["worktree"], str(self.worktree))
        self.assertEqual((self.ticket().state, self.ticket().fix_rounds, len(self.reviewers())), ("coding", 1, 1))
        self.assertEqual([lease.role for lease in self.leases()], ["coder"])

    def test_push_sets_push_and_starts_nothing(self):
        self.green()
        self.assertTrue(self.verdict("PUSH")["accepted"])
        for _ in range(3):
            self.check()
        self.assertEqual((self.ticket().state, self.leases(), len(self.starts())), ("push", [], 1))

    def test_stale_sha_verdict_is_recorded_and_routes_nothing(self):
        self.green()
        self.assertEqual(self.verdict("FIX", STALE), {"accepted": False, "verdict": "FIX", "sha": STALE, "reviewed": SHA})
        self.check()
        self.assertEqual(self.recorded(), [])
        self.assertEqual((self.ticket().state, self.ticket().fix_rounds, self.coders()), ("reviewing", 0, []))

    def test_a_coder_review_claim_blocks_the_handoff_so_the_loop_never_seats(self):
        self.assertTrue(self.claim()["admitted"])
        self.progress.write_text(SHA, encoding="utf-8")
        code, output = self.invoke("--pushed", SHA)
        self.assertEqual(code, 1, output)
        self.assertIn("Finish any reviewer", output)
        self.runs(run(conclusion="success"))
        for _ in range(3):
            self.check()
        self.assertEqual((self.reviewers(), [lease.role for lease in self.leases()]), ([], ["coder"]))

    def test_a_loop_review_claim_refuses_a_coder_started_review(self):
        self.green()
        session = LeaseSession("ctx_late", "term_late", "mac", "acct-mac", ROUTE, "normal")
        with open_project(self.project.database) as store:
            store.open_lease(1, "coder", repository=REPO, stage="Reviewing", session=session)
        reply = self.claim(("ctx_late", "term_late"))
        self.assertEqual((reply["admitted"], reply["attempt"]["owner"], reply["attempt"]["phase"]),
                         (False, "loop", "bound"))
        self.assertEqual(len(self.reviewers()), 1)

    def test_third_fix_round_raises_needs_a_decision(self):
        self.green()
        with open_project(self.project.database) as store:
            store._connection.execute("UPDATE tickets SET fix_rounds = 2")
            store._connection.commit()
        self.verdict("FIX")
        for _ in range(3):
            result = self.check()
        self.assertEqual((self.ticket().state, self.ticket().fix_rounds), ("fix", 3))
        self.assertEqual((self.leases(), self.coders()), ([], []))
        self.assertEqual([entry["reason"] for entry in result["decisions"]], ["stuck: 3 FIX rounds"])

    def test_remote_verdict_over_tracking_records_routes_and_ends_the_session(self):
        self.green()
        terminal = self.reviewer().session.terminal
        code, output, github, orca = self.remote_verdict("FIX")
        self.assertEqual(code, 0, output)
        [(_, posted)] = [call.args[1:] for call in github.return_value.comment.call_args_list]
        self.assertTrue(posted.startswith(f"REVIEW VERDICT: FIX {SHA}"))
        orca.return_value.close_terminal.assert_called_once_with(terminal)
        orca.return_value.send_text.assert_not_called()
        self.assertEqual([tuple(row) for row in self.recorded()], [(SHA, "FIX", FINDING)])
        self.assertEqual([(lease.role, lease.stage) for lease in self.leases()], [("reviewer", "Verdict")])
        self.check()
        self.assertEqual((self.ticket().state, self.ticket().fix_rounds), ("fix", 1))
        self.assertEqual((self.leases(), self.coders()), ([], []))
        self.comment.assert_not_called()

    def test_repeated_verdict_for_the_same_sha_records_and_routes_once(self):
        self.green()
        lease = self.reviewer()
        first = self.verdict("FIX")
        self.assertEqual(self.verdict("FIX", lease=lease), first)
        self.check()
        self.assertEqual([tuple(row) for row in self.recorded()], [(SHA, "FIX", FINDING)])
        self.assertEqual((self.ticket().state, self.ticket().fix_rounds), ("fix", 1))
