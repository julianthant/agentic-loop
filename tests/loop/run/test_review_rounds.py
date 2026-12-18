import io
import os
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

from fleet.cli import main
from fleet.cli.track import api
from fleet.loop.run.rounds import reconcile_round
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

    def test_fix_wakes_parked_coder_with_the_findings(self):
        original = self.make_parkable()
        self.green()
        self.assertTrue(self.verdict("FIX")["accepted"])
        for _ in range(5):
            self.check()
        [mail] = [fields for verb, fields in self.orcas["mac"].calls if verb == "send_mail"]
        self.assertEqual(mail["to"], original.terminal)
        self.assertIn(FINDING, mail["body"])
        self.assertIn("Address the review findings", mail["body"])
        self.assertEqual([lease.session for lease in self.leases()], [original])
        self.assertEqual(self.coders(), [])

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

    def test_a_legacy_reviewer_keeps_its_lease_and_blocks_the_coder_handoff(self):
        session = LeaseSession("ctx_legacy", "term_legacy", "mac", "acct-mac", OTHER, "normal")
        with patch.dict(os.environ, {"FLEET_API_URL": self.url}):
            api("leases", {"action": "open", "role": "reviewer", "stage": "Reviewing", "commit": SHA,
                           "session": session.__dict__,
                           "spawned_by": {"dispatch": "ctx_old_1", "terminal": "term_old_1"}}, repo=REPO, number=1)
        self.progress.write_text(SHA, encoding="utf-8")
        code, output = self.invoke("--pushed", SHA)
        self.assertEqual(code, 1, output)
        self.assertIn("Finish any reviewer", output)
        self.runs(run(conclusion="success"))
        for _ in range(3):
            self.check()
        self.assertEqual(self.reviewers(), [])
        self.assertEqual(self.reviewer().session, session)
        self.assertEqual(self.verdict("PUSH"), {"legacy": True})
        self.assertEqual(self.recorded(), [])

    def test_the_loop_does_not_claim_a_green_round_while_a_coder_is_leased(self):
        self.push()
        self.runs(run(conclusion="success"))
        self.check()
        self.assertEqual(self.ticket().state, "ci_green")
        self.open_lease(age=0)
        self.check()
        with open_project(self.project.database) as store:
            self.assertIsNone(store.review_attempt(1))
            store.delete_lease(1, "coder")
        self.assertEqual(self.reviewers(), [])
        self.check()
        self.assertEqual(len(self.reviewers()), 1)

    def test_pending_ci_without_a_verdict_uses_the_cached_issue(self):
        self.push()
        with patch.object(self.tracking, "fresh_issue") as fresh:
            reconcile_round(self.loop, self.project, self.ticket(), False)
        fresh.assert_not_called()

    def test_third_fix_round_holds_until_a_later_trusted_fix_count_ruling(self):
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

        with open_project(self.project.database) as store:
            parked_at = store.parked_coder(1).parked_at
            reviewed_at = int(store.canonical_verdict(REPO, 1, SHA).recorded_at)
        settled_at = int(self.ticket().updated_at)
        ruling = "Ruling: address the findings"
        reset = f"{ruling}\nResets: FIX count"

        def comment(body, at, author="OWNER"):
            return {"body": body, "author_association": author,
                    "created_at": datetime.fromtimestamp(at, timezone.utc).isoformat()}

        comments = [
            comment(reset, reviewed_at - 1),
            comment(ruling, settled_at + 1),
            comment(reset, settled_at + 2, "NONE"),
            comment(f"{ruling}\nScope only\nResets: FIX count", settled_at + 3),
            comment(f"{ruling}\nResets: CI count", settled_at + 4),
            comment(reset + " ", settled_at + 5),
        ]
        self.tracking.rows[0]["comments"] = comments
        self.clock.now = settled_at + 7
        self.check()
        held = self.check()
        self.assertEqual([entry["reason"] for entry in held["decisions"]], ["stuck: 3 FIX rounds"])
        self.assertEqual(self.coders(), [])

        comments.append(comment(reset, settled_at + 6, "COLLABORATOR"))
        withdrawn = self.tracking.rows[0] | {"comments": comments[:-1]}
        with patch.object(self.tracking, "fresh_issue", return_value=withdrawn):
            self.check()
            self.assertEqual(self.ticket().fix_rounds, 3)
        results = [self.check() for _ in range(4)]
        seconds = int(self.clock.now - parked_at)
        self.assertEqual([(action["attempt"], action["state"]) for result in results for action in result["actions"]
                          if action["kind"] == "fix_round" and action["state"].startswith("started")],
                         [(0, f"started cold after {seconds} seconds parked")])
        self.assertEqual(results[-1]["decisions"], [])
        self.assertEqual((self.ticket().state, self.ticket().fix_rounds), ("coding", 0))
        [started] = self.coders()
        self.assertIn(FINDING, started["brief"])

    def test_remote_verdict_over_tracking_records_routes_and_ends_the_session(self):
        self.green()
        session = self.reviewer().session
        code, output, github, orca = self.remote_verdict("FIX")
        self.assertEqual(code, 0, output)
        self.assertIn("Fleet will publish it", output)
        github.return_value.comment.assert_not_called()
        orca.return_value.close_terminal.assert_not_called()
        orca.return_value.send_text.assert_not_called()
        orca.return_value.send_mail.assert_not_called()
        self.assertEqual([tuple(row) for row in self.recorded()], [(SHA, "FIX", FINDING)])
        self.assertEqual([(lease.role, lease.stage) for lease in self.leases()], [("reviewer", "Verdict")])
        self.check()
        self.assertEqual((self.ticket().state, self.ticket().fix_rounds), ("fix", 1))
        self.assertEqual((self.leases(), self.coders()), ([], []))
        self.assertEqual(self.orcas["mac"].workers[0]["dispatchId"], session.dispatch)
        self.assertEqual(self.orcas["mac"].workers[0]["state"], "stopped")
        self.comment.assert_called_once_with(REPO, 1, f"REVIEW VERDICT: FIX {SHA}\nTier: normal\n\n{FINDING}",
                                             by="Posted by Codex (reviewer)")

    def test_repeated_verdict_for_the_same_sha_records_and_routes_once(self):
        self.green()
        lease = self.reviewer()
        first = self.verdict("FIX")
        self.assertEqual(self.verdict("FIX", lease=lease), first)
        self.check()
        self.assertEqual([tuple(row) for row in self.recorded()], [(SHA, "FIX", FINDING)])
        self.assertEqual((self.ticket().state, self.ticket().fix_rounds), ("fix", 1))
