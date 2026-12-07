import io
import os
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import MagicMock, patch

from fleet.cli import main
from fleet.cli import verdict as verdict_cli
from fleet.cli.track import TrackingError
from fleet.github.client import GitHubError
from fleet.store import LeaseSession, open_project

from .support import REPO
from .test_review_rounds import FINDING, OTHER, ReviewCase
from .test_rounds import SHA, run

NEXT = "2" * 40
URL = "https://github.test/c/1"


def trusted(body, url="https://github.test/c/legacy"):
    return {"body": body, "author_association": "OWNER", "html_url": url}


class VerdictSettlementTest(ReviewCase):
    def setUp(self):
        super().setUp()
        self.thread = []
        self.poller.comments = lambda repository, number: self.thread
        self.tracking.rows[0]["comments"] = self.thread
        self.github = MagicMock()
        self.github.return_value.comment.side_effect = self.post

    def post(self, repo, number, body):
        self.thread.append(trusted(body, URL))
        return URL

    def cli(self, verdict, session, findings=FINDING):
        path = self.dir / "findings.md"
        path.write_text(findings, encoding="utf-8")
        env = {"FLEET_REPO": REPO, "FLEET_ISSUE": "1", "FLEET_ROLE": "reviewer", "FLEET_API_URL": self.url,
               "FLEET_DB": "", "FLEET_DISPATCH_ID": session.dispatch, "ORCA_TERMINAL_HANDLE": session.terminal}
        output = io.StringIO()
        with (patch.dict(os.environ, env), patch("fleet.cli.verdict.GitHub", self.github),
              patch("fleet.cli.verdict.Orca"), redirect_stdout(output), redirect_stderr(output)):
            code = main(["verdict", verdict, "--body-file", str(path)])
        return code, output.getvalue()

    def lose_reply(self, action):
        api, lost = verdict_cli.api, []

        def once(route, body=None, **query):
            reply = api(route, body, **query) if body is not None else api(route, **query)
            if body is not None and body.get("action") == action and not lost:
                lost.append(reply)
                raise TrackingError("leases: reply lost")
            return reply
        return patch("fleet.cli.verdict.api", side_effect=once)

    def bodies(self):
        return [call.args[2] for call in self.github.return_value.comment.call_args_list]

    def test_cli_replay_before_loop_settlement_never_posts_the_stored_verdict(self):
        self.green()
        session = self.reviewer().session
        with self.lose_reply("verdict"):
            self.assertEqual(self.cli("FIX", session)[0], 1)
        code, output = self.cli("PUSH", session, "1. Edited.")
        self.assertEqual(code, 0, output)
        self.assertEqual(self.bodies(), [])
        self.check()
        self.comment.assert_called_once_with(REPO, 1, f"REVIEW VERDICT: FIX {SHA}\nTier: normal\n\n{FINDING}")
        self.assertEqual((self.ticket().state, self.ticket().fix_rounds), ("fix", 1))

    def test_lost_post_reply_waits_for_delayed_comment_visibility_without_reposting(self):
        self.green()
        self.assertTrue(self.verdict("FIX")["accepted"])
        body = f"REVIEW VERDICT: FIX {SHA}\nTier: normal\n\n{FINDING}"
        self.comment.side_effect = GitHubError("comment reply lost")
        self.check()
        self.clock.now += 600
        self.check()
        self.comment.assert_called_once_with(REPO, 1, body)
        self.assertEqual((self.ticket().state, self.ticket().fix_rounds), ("reviewing", 0))
        self.thread.append(trusted(body, URL))
        self.clock.now += 600
        self.check()
        self.comment.assert_called_once()
        self.assertEqual((self.ticket().state, self.ticket().fix_rounds), ("fix", 1))
        with open_project(self.project.database) as store:
            self.assertEqual(store.canonical_verdict(REPO, 1, SHA).url, URL)

    def test_a_lost_reply_then_a_push_retry_publishes_and_routes_only_the_recorded_fix(self):
        self.green()
        session = self.reviewer().session
        with self.lose_reply("verdict"):
            self.assertEqual(self.cli("FIX", session)[0], 1)
        code, output = self.cli("PUSH", session, "1. Edited.")
        self.assertEqual(code, 0, output)
        self.assertEqual(self.bodies(), [f"REVIEW VERDICT: FIX {SHA}\nTier: normal\n\n{FINDING}"])
        self.check()
        self.assertEqual((self.ticket().state, self.ticket().fix_rounds, self.leases()), ("fix", 1, []))
        self.remote_head.side_effect = GitHubError("GitHub is down")
        code, output = self.cli("PUSH", session, "1. Edited again.")
        self.assertEqual((code, output.splitlines()[-1]), (0, URL), output)
        self.assertEqual((len(self.bodies()), self.ticket().fix_rounds), (1, 1))

    def test_a_comment_that_landed_before_its_reply_was_lost_is_reused_by_the_loop(self):
        self.green()
        session = self.reviewer().session
        self.github.return_value.comment.side_effect = self.post_then_fail
        self.assertEqual(self.cli("FIX", session)[0], 1)
        with patch("fleet.github.client.GitHub.comment") as loop_comment:
            self.check()
        loop_comment.assert_not_called()
        with open_project(self.project.database) as store:
            self.assertEqual(store.canonical_verdict(REPO, 1, SHA).url, URL)
        self.assertEqual((len(self.thread), self.ticket().state), (1, "fix"))

    def post_then_fail(self, *args):
        self.post(*args)
        raise GitHubError("comment reply lost")

    def test_a_dead_cli_leaves_publication_to_the_loop_after_the_reviewer_stops(self):
        self.green()
        self.assertTrue(self.verdict("FIX")["accepted"])
        self.check()
        self.comment.assert_called_once()
        with open_project(self.project.database) as store:
            self.assertEqual(store.canonical_verdict(REPO, 1, SHA).url, "https://github.test/c/verdict")

    def test_a_trusted_pre_upgrade_comment_is_adopted_with_its_findings(self):
        self.green()
        self.thread.append(trusted(f"REVIEW VERDICT: FIX {SHA}\nTier: normal\n\n1. The original finding."))
        code, output = self.cli("PUSH", self.reviewer().session, "1. Something else.")
        self.assertEqual(code, 0, output)
        self.assertEqual(self.bodies(), [])
        self.check()
        self.assertEqual((self.ticket().state, self.ticket().notes), ("fix", "1. The original finding."))

    def test_conflicting_trusted_comments_hold_the_round_for_a_decision(self):
        self.green()
        self.thread += [trusted(f"REVIEW VERDICT: FIX {SHA}\nTier: normal\n\n1. Fix."),
                        trusted(f"REVIEW VERDICT: PUSH {SHA}\nTier: normal\n\nFine.")]
        code, output = self.cli("PUSH", self.reviewer().session)
        self.assertEqual(code, 1, output)
        self.assertIn("disagree", output)
        self.assertEqual((self.recorded(), self.ticket().state), ([], "reviewing"))

    def test_a_submission_for_another_head_never_settles_that_head_later(self):
        self.green()
        reviewer = self.reviewer().session
        self.assertFalse(self.verdict("PUSH", NEXT)["accepted"])
        self.assertTrue(self.verdict("FIX")["accepted"])
        for _ in range(3):
            self.check()
        coder = next(lease for lease in self.leases() if lease.role == "coder").session
        self.push(NEXT, owner=(coder.dispatch, coder.terminal))
        self.tracking.branch_heads = {"task/a": NEXT}
        self.runs(run(sha=NEXT, conclusion="success"))
        for _ in range(3):
            self.check()
        self.assertEqual((self.ticket().state, self.reviewer().commit), ("reviewing", NEXT))
        self.assertNotEqual(self.reviewer().session, reviewer)
        self.assertTrue(self.verdict("PUSH", NEXT)["accepted"])
        self.check()
        self.assertEqual(self.ticket().state, "push")

    def test_a_branch_moved_before_green_settlement_consumes_no_prior_verdict(self):
        session = LeaseSession("ctx_legacy", "term_legacy", "mac", "acct-mac", OTHER, "normal")
        with open_project(self.project.database) as store:
            store.open_lease(1, "reviewer", repository=REPO, stage="Reviewing", session=session, commit=SHA)
        self.assertTrue(self.verdict("PUSH")["accepted"])
        self.check()
        self.push()
        self.remote_head.return_value = NEXT
        self.runs(run(conclusion="success"))
        for _ in range(3):
            result = self.check()
        self.assertNotEqual(self.ticket().state, "push")
        self.assertIn("moved from the handed-off", result["decisions"][0]["reason"])

    def test_pre_upgrade_verdict_rows_become_evidence_and_route_nothing(self):
        with open_project(self.project.database) as store:
            store._connection.execute("DROP TABLE verdicts")
            store._connection.execute("CREATE TABLE verdicts (repository TEXT, issue INTEGER, sha TEXT, verdict TEXT, "
                                      "findings TEXT, recorded_at REAL)")
            store._connection.execute("INSERT INTO verdicts VALUES (?, 1, ?, 'PUSH', 'old', 1)", (REPO, SHA))
            store._connection.commit()
        self.green()
        with open_project(self.project.database) as store:
            evidence = store._connection.execute("SELECT sha, verdict FROM verdict_evidence").fetchall()
        self.assertEqual(([tuple(row) for row in evidence], self.recorded()), ([(SHA, "PUSH")], []))
        self.assertEqual(self.ticket().state, "reviewing")
