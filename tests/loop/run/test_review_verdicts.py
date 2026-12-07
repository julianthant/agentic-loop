import os
from dataclasses import replace
from unittest.mock import patch

from fleet.cli.track import api
from fleet.loop.decide import Ticket
from fleet.loop.run.rounds import plan as rounds_plan
from fleet.store import LeaseSession, open_project

from .support import REPO, ROUTE
from .test_review_rounds import FINDING, OTHER, ReviewCase
from .test_rounds import SHA, run

MOVED = "8" * 40
V205 = """CREATE TABLE tickets (repository TEXT NOT NULL, issue INTEGER NOT NULL, state TEXT NOT NULL, head_sha TEXT,
    branch TEXT NOT NULL, worktree TEXT NOT NULL, ci_rounds INTEGER NOT NULL, tier TEXT NOT NULL,
    updated_at REAL NOT NULL, host TEXT NOT NULL, dispatch TEXT NOT NULL, terminal TEXT NOT NULL, blocked TEXT,
    notes TEXT, PRIMARY KEY (repository, issue))"""


class ReviewVerdictTest(ReviewCase):
    def test_stale_submission_keeps_the_active_reviewer_lease(self):
        self.green()
        lease = self.reviewer()
        self.verdict("FIX", "9" * 40)
        self.assertEqual(self.reviewer().session, lease.session)

    def test_branch_moved_after_handoff_routes_no_push(self):
        self.green()
        self.remote_head.return_value = MOVED
        self.assertTrue(self.verdict("PUSH")["accepted"])
        result = self.check()
        self.assertEqual((self.ticket().state, self.leases()), ("reviewing", []))
        self.assertIn("moved from the handed-off", self.ticket().blocked)
        self.assertIn("moved from the handed-off", self.check()["decisions"][0]["reason"])
        self.assertIsNotNone(result)

    def test_branch_moved_before_launch_starts_no_reviewer_and_raises_a_decision(self):
        self.push()
        self.remote_head.return_value = MOVED
        self.runs(run(conclusion="success"))
        for _ in range(3):
            result = self.check()
        self.assertEqual((self.reviewers(), self.leases()), ([], []))
        self.assertIn("moved from the handed-off", result["decisions"][0]["reason"])

    def test_conflicting_replay_keeps_the_first_verdict(self):
        self.green()
        lease = self.reviewer()
        first = self.verdict("FIX")
        self.assertEqual(self.verdict("PUSH", lease=lease), first)
        self.check()
        self.assertEqual([tuple(row) for row in self.recorded()], [(SHA, "FIX", FINDING)])
        self.assertEqual((self.ticket().state, self.ticket().fix_rounds), ("fix", 1))
        [(_, posted)] = [call.args[1:] for call in self.comment.call_args_list]
        self.assertTrue(posted.startswith(f"REVIEW VERDICT: FIX {SHA}\nTier: normal\n\n{FINDING}"))

    def test_replay_after_a_lost_response_returns_the_recorded_verdict(self):
        self.green()
        lease = self.reviewer()
        first = self.verdict("FIX")
        self.assertEqual(self.verdict("FIX", lease=lease), first)
        self.check()
        self.assertEqual((self.ticket().state, self.ticket().fix_rounds), ("fix", 1))

    def test_legacy_verdict_recorded_before_handoff_is_consumed_at_green(self):
        session = LeaseSession("ctx_legacy", "term_legacy", "mac", "acct-mac", OTHER, "normal")
        with open_project(self.project.database) as store:
            store.open_lease(1, "reviewer", repository=REPO, stage="Reviewing", session=session, commit=SHA)
        code, output, github, orca = self.remote_verdict("FIX")
        self.assertEqual(code, 0, output)
        [(_, _, body)] = [call.args for call in github.return_value.comment.call_args_list]
        self.tracking.rows[0]["comments"] = [{"body": body, "author_association": "OWNER", "html_url": output.strip()}]
        orca.return_value.send_text.assert_called_once()
        self.assertEqual([lease.role for lease in self.leases()], ["coder"])
        self.push()
        self.runs(run(conclusion="success"))
        for _ in range(3):
            self.check()
        self.assertEqual(self.reviewers(), [])
        [started] = self.coders()
        self.assertIn(FINDING, started["brief"])
        self.assertEqual((self.ticket().state, self.ticket().fix_rounds), ("coding", 1))

    def test_a_restarted_fix_coder_keeps_the_review_goal_and_findings(self):
        self.green()
        self.verdict("FIX")
        self.check()
        self.check()
        self.orcas["mac"].workers[-1]["state"] = "stopped"
        for _ in range(3):
            self.check()
        first, second = self.coders()
        self.assertIn("Address the review findings", second["brief"])
        self.assertIn(FINDING, second["brief"])
        self.assertNotIn("Task CI failed", second["brief"])

    def test_upgraded_rounds_recover_the_coder_route_or_raise_a_decision(self):
        with open_project(self.project.database) as store:
            store._connection.execute("DROP TABLE tickets")
            store._connection.execute(V205)
            store._connection.executemany("INSERT INTO tickets VALUES (?, ?, ?, ?, 'task/a', ?, 0, 'normal', 1, 'mac', "
                                          "'ctx', 'term', NULL, NULL)",
                                          [(REPO, 1, "ci_green", SHA, str(self.worktree)),
                                           (REPO, 2, "ci_pending", SHA, str(self.worktree))])
            store._connection.execute("INSERT INTO coder_sessions VALUES (1, 'ctx_route', 'codex/gpt-sol/medium', 5, NULL)")
            store._connection.commit()
        with open_project(self.project.database) as store:
            rounds = store.ticket_rounds(REPO)
        self.assertEqual((rounds[1].coder_route, rounds[2].coder_route), ("codex/gpt-sol/medium", None))
        ticket = Ticket(2, True, "In Progress", "M", type="Task")
        _, planned, flags = rounds_plan({2: ticket}, {2: replace(rounds[2], state="ci_green")}, [])
        self.assertEqual(planned, [])
        self.assertIn("no recorded coder route", flags[0]["reason"])

    def test_no_fix_coder_starts_until_the_reviewer_stop_is_confirmed(self):
        self.green()
        self.verdict("FIX")
        with patch("fleet.loop.run.reviews.stop_confirmed", return_value=False):
            for _ in range(3):
                self.check()
        self.assertEqual(([lease.stage for lease in self.leases()], self.coders()), (["Verdict"], []))
        for _ in range(3):
            self.check()
        self.assertEqual([lease.role for lease in self.leases()], ["coder"])
        self.assertEqual(len(self.coders()), 1)

    def test_dead_reviewer_is_replaced_in_place_on_the_same_head_keeping_its_answer(self):
        self.green()
        dead = self.reviewer()
        with open_project(self.project.database) as store:
            store._connection.execute("UPDATE leases SET updated_at = ?, harness = NULL WHERE role = 'reviewer'",
                                      (self.clock.now - 100_000,))
            store._connection.execute("INSERT INTO questions VALUES ('ask:1', 1, 'reviewer', ?, 'use the saved value', "
                                      "NULL, 1)", (dead.session.dispatch,))
            store._connection.commit()
        for worker in self.orcas["mac"].workers:
            if worker["dispatchId"] == dead.session.dispatch:
                worker["state"] = "stopped"
        for _ in range(3):
            self.check()
        replacement = self.reviewer()
        self.assertNotEqual(replacement.session.dispatch, dead.session.dispatch)
        self.assertEqual((replacement.commit, self.ticket().state, len(self.reviewers())), (SHA, "reviewing", 2))
        delivered = [call for verb, call in self.orcas["mac"].calls if verb in ("send_mail", "send_text")
                     and "use the saved value" in call.get("body", call.get("text", ""))]
        self.assertEqual({call.get("to", call.get("terminal")) for call in delivered}, {replacement.session.terminal})

    def answered(self, role, dispatch, question):
        with open_project(self.project.database) as store:
            store._connection.execute("INSERT INTO questions VALUES (?, 1, ?, ?, 'use the saved value', NULL, 1)",
                                      (question, role, dispatch))
            store._connection.commit()

    def replace(self, role, old, new, **fields):
        with patch.dict(os.environ, {"FLEET_API_URL": self.url}):
            api("leases", {"action": "replace", "role": role, "dispatch": old.dispatch, "terminal": old.terminal,
                           "session": new.__dict__, **fields}, repo=REPO, number=1)

    def delivered_to(self):
        self.check()
        return {call.get("to", call.get("terminal")) for verb, call in self.orcas["mac"].calls
                if verb in ("send_mail", "send_text") and "use the saved value" in call.get("body", call.get("text", ""))}

    def test_an_answer_committed_before_reviewer_retirement_reaches_the_successor(self):
        old = LeaseSession("ctx_legacy", "term_legacy", "mac", "acct-mac", OTHER, "normal")
        with open_project(self.project.database) as store:
            store.open_lease(1, "reviewer", repository=REPO, stage="Reviewing", session=old, commit=SHA)
        self.answered("reviewer", old.dispatch, "ask:7")
        new = LeaseSession("ctx_next", "term_next", "mac", "acct-mac", OTHER, "normal")
        self.replace("reviewer", old, new, stage="Reviewing", commit=SHA, author_route=ROUTE, previously=0)
        self.assertEqual(self.delivered_to(), {"term_next"})

    def test_an_advisor_replacement_delivers_the_pending_answer_to_the_new_advisor(self):
        old = LeaseSession("ctx_adv", "term_adv", "mac", "acct-mac", OTHER, "hard")
        with open_project(self.project.database) as store:
            store.open_lease(1, "advisor", repository=REPO, stage="Advising", session=old, commit=SHA)
        self.answered("advisor", old.dispatch, "ask:8")
        new = LeaseSession("ctx_adv2", "term_adv2", "mac", "acct-mac", OTHER, "hard")
        self.replace("advisor", old, new, stage="Advising", commit=MOVED)
        self.assertEqual(self.delivered_to(), {"term_adv2"})
        [advisor] = [lease for lease in self.leases() if lease.role == "advisor"]
        self.assertEqual((advisor.session, advisor.commit), (new, MOVED))
