import os
from unittest.mock import patch

from fleet.cli.track import api
from fleet.store import LeaseSession, open_project

from .support import MACHINE, REPO, ROUTE
from .test_rounds import SHA, RoundCase, run

OTHER = "codex/gpt-astra/medium"
STALE = "9" * 40
FINDING = "1. The retry drops the saved value."


class ReviewRoundsTest(RoundCase):
    def setUp(self):
        super().setUp()
        self.loop.machine = {**MACHINE, "tiers": {**MACHINE["tiers"], "normal": [ROUTE, OTHER]}}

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

    def verdict(self, verdict, commit=SHA):
        lease = self.reviewer()
        with patch.dict(os.environ, {"FLEET_API_URL": self.url}):
            return api("leases", {"action": "verdict", "role": "reviewer", "dispatch": lease.session.dispatch,
                                  "terminal": lease.session.terminal, "verdict": verdict, "commit": commit,
                                  "findings": FINDING, "log": {"kind": "verdict_posted", "text": verdict}},
                       repo=REPO, number=1)

    def recorded(self):
        with open_project(self.project.database) as store:
            return store._connection.execute("SELECT sha, verdict, findings FROM verdicts").fetchall()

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
        self.assertEqual(self.verdict("FIX"), {"routed": True})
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
        self.assertEqual(self.verdict("PUSH"), {"routed": True})
        for _ in range(3):
            self.check()
        self.assertEqual((self.ticket().state, self.leases(), len(self.starts())), ("push", [], 1))

    def test_stale_sha_verdict_is_recorded_and_routes_nothing(self):
        self.green()
        self.assertEqual(self.verdict("FIX", STALE), {"routed": False})
        self.check()
        self.assertEqual([tuple(row) for row in self.recorded()], [(STALE, "FIX", FINDING)])
        self.assertEqual((self.ticket().state, self.ticket().fix_rounds, self.coders()), ("reviewing", 0, []))

    def test_coder_started_review_and_loop_never_double_seat(self):
        self.push()
        self.runs(run(conclusion="success"))
        self.check()
        coder_started = LeaseSession("ctx_review", "term_review", "mac", "acct-mac", OTHER, "normal")
        start_worker = self.orcas["mac"].start_worker

        def race(**start):
            with open_project(self.project.database) as store:
                if not store.list_leases():
                    store.open_lease(1, "reviewer", repository=REPO, stage="Reviewing", session=coder_started,
                                     commit=SHA)
            return start_worker(**start)

        with patch.object(self.orcas["mac"], "start_worker", side_effect=race):
            for _ in range(3):
                self.check()
        self.assertEqual(self.reviewer().session, coder_started)
        self.assertEqual((self.ticket().state, len(self.reviewers())), ("ci_green", 1))
        for _ in range(2):
            self.check()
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
