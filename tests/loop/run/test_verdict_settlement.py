import io
import json
import os
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from fleet.cli import main
from fleet.cli import verdict as verdict_cli
from fleet.cli.track import TrackingError
from fleet.github.client import GitHub, GitHubError
from fleet.store import LeaseSession, open_project

from .support import REPO
from .test_review_rounds import FINDING, OTHER, ReviewCase
from .test_rounds import SHA, run

NEXT = "2" * 40
URL = "https://github.test/c/1"
POSTED = SimpleNamespace(returncode=0, stdout=json.dumps({"html_url": URL}).encode(), stderr=b"")
GITHUB_COMMENT = GitHub.comment
READY = f"REVIEW VERDICT: PUSH {SHA}\nTier: normal\n\nReady."


def trusted(body, url="https://github.test/c/legacy"):
    return {"body": body, "author_association": "OWNER", "html_url": url}


class VerdictCase(ReviewCase):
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

    @contextmanager
    def transport(self, outcomes):
        with (patch.object(GitHub, "comment", GITHUB_COMMENT),
              patch("fleet.loop.run.settlement.gh", side_effect=outcomes) as command):
            yield command

    def open_legacy_reviewer(self, commit=SHA):
        session = LeaseSession("ctx_legacy", "term_legacy", "mac", "acct-mac", OTHER, "normal")
        with patch.dict(os.environ, {"FLEET_API_URL": self.url}):
            verdict_cli.api("leases", {"action": "open", "role": "reviewer", "stage": "Reviewing", "commit": commit,
                                       "session": session.__dict__}, repo=REPO, number=1)
        return session

    def handed_off_green(self):
        self.push()
        self.runs(run(conclusion="success"))
        self.check()
        self.assertEqual((self.ticket().state, self.reviewers()), ("ci_green", []))

    def ticks(self):
        return [self.check() for _ in range(3)][-1]

    def settled(self, *, state, fix_rounds):
        self.assertEqual((self.ticket().state, self.ticket().fix_rounds, self.reviewers()), (state, fix_rounds, []))


class VerdictSettlementTest(VerdictCase):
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
        with self.transport(GitHubError("comment reply lost")) as command:
            self.check()
            self.clock.now += 600
            self.check()
        command.assert_called_once()
        self.assertEqual(json.loads(command.call_args.args[1]), {"body": body})
        self.assertEqual((self.ticket().state, self.ticket().fix_rounds), ("reviewing", 0))
        self.assertIn("publication", self.ticket().blocked)
        self.thread.append(trusted(body, URL))
        self.clock.now += 600
        self.check()
        self.comment.assert_not_called()
        self.assertEqual((self.ticket().state, self.ticket().fix_rounds), ("fix", 1))
        self.assertIsNone(self.ticket().blocked)
        with open_project(self.project.database) as store:
            self.assertEqual(store.canonical_verdict(REPO, 1, SHA).url, URL)

    def test_a_crash_before_post_can_be_retried(self):
        self.green()
        self.assertTrue(self.verdict("FIX")["accepted"])
        with patch("fleet.loop.run.settlement.GitHub", side_effect=RuntimeError("loop stopped before send")):
            self.check()
        self.comment.assert_not_called()
        self.clock.now += 61
        self.check()
        self.comment.assert_called_once()
        self.assertEqual((self.ticket().state, self.ticket().fix_rounds), ("fix", 1))

    def test_a_post_that_could_not_start_is_retried(self):
        self.green()
        self.assertTrue(self.verdict("FIX")["accepted"])
        error = GitHubError("gh could not start")
        error.__cause__ = FileNotFoundError("gh")
        with self.transport([error, POSTED]) as command:
            self.check()
            self.clock.now += 61
            self.check()
        self.assertEqual(command.call_count, 2)
        self.assertEqual((self.ticket().state, self.ticket().fix_rounds), ("fix", 1))

    def test_a_definite_github_refusal_can_be_retried(self):
        self.green()
        self.assertTrue(self.verdict("FIX")["accepted"])
        refused = SimpleNamespace(returncode=1, stdout=b'{"message":"Forbidden","status":"403"}',
                                  stderr=b"gh: Forbidden (HTTP 403)\n")
        with self.transport([refused, POSTED]) as command:
            self.check()
            self.clock.now += 61
            self.check()
        self.assertEqual(command.call_count, 2)
        self.assertEqual((self.ticket().state, self.ticket().fix_rounds), ("fix", 1))

    def test_an_unknown_post_that_never_appears_raises_one_decision_and_keeps_the_verdict(self):
        self.green()
        lease = self.reviewer()
        self.assertTrue(self.verdict("FIX")["accepted"])
        with self.transport(GitHubError("comment reply lost")) as command:
            self.check()
            self.clock.now += 61
            self.check()
            self.assertIsNone(self.ticket().blocked)
            self.clock.now += 600
            self.check()
            result = self.check()
        command.assert_called_once()
        [decision] = result["decisions"]
        self.assertIn("publication", decision["reason"])
        self.assertEqual((self.ticket().state, self.ticket().fix_rounds), ("reviewing", 0))
        self.assertEqual(self.reviewer().session, lease.session)
        self.assertEqual([tuple(row) for row in self.recorded()], [(SHA, "FIX", FINDING)])

    def test_a_lost_reply_then_a_push_retry_publishes_and_routes_only_the_recorded_fix(self):
        self.green()
        session = self.reviewer().session
        with self.lose_reply("verdict"):
            self.assertEqual(self.cli("FIX", session)[0], 1)
        code, output = self.cli("PUSH", session, "1. Edited.")
        self.assertEqual(code, 0, output)
        self.assertEqual(self.bodies(), [])
        self.comment.side_effect = self.post
        self.check()
        self.assertEqual((self.ticket().state, self.ticket().fix_rounds, self.leases()), ("fix", 1, []))
        self.remote_head.side_effect = GitHubError("GitHub is down")
        self.assertEqual(self.cli("PUSH", SimpleNamespace(dispatch=session.dispatch, terminal="other"))[0], 1)
        code, output = self.cli("PUSH", session, "1. Edited again.")
        self.assertEqual((code, output.splitlines()[-1]), (0, URL), output)
        self.assertEqual((len(self.bodies()), self.ticket().fix_rounds), (0, 1))
        self.comment.assert_called_once_with(REPO, 1, f"REVIEW VERDICT: FIX {SHA}\nTier: normal\n\n{FINDING}")

    def test_a_comment_that_landed_before_its_reply_was_lost_is_reused_by_the_loop(self):
        self.green()
        self.assertTrue(self.verdict("FIX")["accepted"])
        with self.transport(self.post_then_fail) as command:
            self.check()
            self.clock.now += 600
            self.check()
        command.assert_called_once()
        with open_project(self.project.database) as store:
            self.assertEqual(store.canonical_verdict(REPO, 1, SHA).url, URL)
        self.assertEqual((len(self.thread), self.ticket().state), (1, "fix"))

    def post_then_fail(self, args, payload):
        self.post(REPO, 1, json.loads(payload)["body"])
        raise GitHubError("comment reply lost")

    def test_a_dead_cli_leaves_publication_to_the_loop_after_the_reviewer_stops(self):
        self.green()
        self.assertTrue(self.verdict("FIX")["accepted"])
        self.check()
        self.comment.assert_called_once()
        with open_project(self.project.database) as store:
            self.assertEqual(store.canonical_verdict(REPO, 1, SHA).url, "https://github.test/c/verdict")

    def test_a_trusted_pre_upgrade_comment_is_adopted_with_its_findings(self):
        self.thread.append(trusted(f"REVIEW VERDICT: FIX {SHA}\nTier: normal\n\n1. The original finding."))
        self.green()
        self.assertEqual(self.reviewers(), [])
        [coder] = self.coders()
        self.assertIn("1. The original finding.", coder["brief"])
        self.comment.assert_not_called()

    def test_conflicting_trusted_comments_hold_the_round_for_a_decision(self):
        self.thread += [trusted(f"REVIEW VERDICT: FIX {SHA}\nTier: normal\n\n1. Fix."),
                        trusted(f"REVIEW VERDICT: PUSH {SHA}\nTier: normal\n\nFine.")]
        self.green()
        self.assertIn("disagree", self.ticket().blocked)
        self.assertEqual((self.recorded(), self.ticket().state, self.reviewers()), ([], "ci_green", []))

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
        self.thread.append(trusted(f"REVIEW VERDICT: PUSH {SHA}\nTier: normal\n\nReady."))
        self.push()
        self.remote_head.return_value = NEXT
        self.runs(run(conclusion="success"))
        for _ in range(3):
            result = self.check()
        self.assertNotEqual(self.ticket().state, "push")
        self.assertIn("moved from the handed-off", result["decisions"][0]["reason"])

    def test_pre_upgrade_verdict_rows_become_evidence_and_route_nothing(self):
        with open_project(self.project.database) as store, store._transaction(immediate=True):
            store._connection.execute("DROP TABLE verdicts")
            store._connection.execute("CREATE TABLE verdicts (repository TEXT, issue INTEGER, sha TEXT, verdict TEXT, "
                                      "findings TEXT, recorded_at REAL)")
            store._connection.execute("INSERT INTO verdicts VALUES (?, 1, ?, 'PUSH', 'old', 1)", (REPO, SHA))
        self.green()
        with open_project(self.project.database) as store:
            evidence = store._connection.execute("SELECT sha, verdict FROM verdict_evidence").fetchall()
        self.assertEqual(([tuple(row) for row in evidence], self.recorded()), ([(SHA, "PUSH")], []))
        self.assertEqual(self.ticket().state, "reviewing")

    def test_a_late_legacy_fix_is_published_and_routed_once_by_the_loop_without_a_second_reviewer(self):
        self.handed_off_green()
        session = self.open_legacy_reviewer()
        with self.lose_reply("verdict"):
            self.assertEqual(self.cli("FIX", session)[0], 1)
        for findings in (FINDING, "1. Edited."):
            code, output = self.cli("FIX", session, findings)
            self.assertEqual(code, 0, output)
        self.assertEqual(self.bodies(), [])
        self.ticks()
        self.comment.assert_called_once_with(REPO, 1, f"REVIEW VERDICT: FIX {SHA}\nTier: normal\n\n{FINDING}")
        self.settled(state="coding", fix_rounds=1)
        self.assertIn(FINDING, self.coders()[0]["brief"])
        self.assertEqual([tuple(row) for row in self.recorded()], [(SHA, "FIX", FINDING)])

    def test_a_late_legacy_push_lets_the_handed_off_head_land_without_review(self):
        self.handed_off_green()
        self.assertEqual(self.cli("PUSH", self.open_legacy_reviewer(), "Ready.")[0], 0)
        self.ticks()
        self.settled(state="push", fix_rounds=0)
        self.assertEqual((self.coders(), self.leases(), self.bodies()), ([], [], []))

    def test_a_late_legacy_retry_with_another_verdict_keeps_the_recorded_one(self):
        self.handed_off_green()
        session = self.open_legacy_reviewer()
        with self.lose_reply("verdict"):
            self.assertEqual(self.cli("FIX", session)[0], 1)
        code, output = self.cli("PUSH", session, "Ready.")
        self.assertEqual(code, 0, output)
        self.assertIn("already has the recorded verdict FIX", output)
        self.check()
        self.comment.assert_called_once_with(REPO, 1, f"REVIEW VERDICT: FIX {SHA}\nTier: normal\n\n{FINDING}")
        self.assertEqual((self.bodies(), self.ticket().fix_rounds), ([], 1))

    def test_a_late_legacy_verdict_waits_for_the_branch_and_holds_a_moved_head(self):
        self.handed_off_green()
        session = self.open_legacy_reviewer()
        self.remote_head.side_effect = GitHubError("GitHub is down")
        self.assertEqual(self.cli("PUSH", session, "Ready.")[0], 0)
        self.check()
        self.settled(state="ci_green", fix_rounds=0)
        self.assertEqual(self.reviewer().session, session)
        self.remote_head.side_effect = None
        self.remote_head.return_value = NEXT
        result = self.ticks()
        self.settled(state="ci_green", fix_rounds=0)
        self.assertIn("moved from the handed-off", result["decisions"][0]["reason"])
        self.assertEqual((self.leases(), self.coders()), ([], []))

    def test_a_late_legacy_verdict_routes_only_after_its_comment_is_confirmed(self):
        self.handed_off_green()
        session = self.open_legacy_reviewer()
        self.assertEqual(self.cli("FIX", session)[0], 0)
        with self.transport(GitHubError("comment reply lost")) as command:
            self.check()
            self.clock.now += 600
            self.check()
            result = self.check()
        command.assert_called_once()
        self.settled(state="ci_green", fix_rounds=0)
        self.assertIn("publication", result["decisions"][0]["reason"])
        self.assertEqual(self.reviewer().session, session)
        self.thread.append(trusted(f"REVIEW VERDICT: FIX {SHA}\nTier: normal\n\n{FINDING}", URL))
        self.ticks()
        self.settled(state="fix", fix_rounds=1)
        self.assertEqual((self.ticket().blocked, len(self.thread), self.bodies(), self.leases()), (None, 1, [], []))
        self.comment.assert_not_called()

    def disagree(self, existing):
        self.handed_off_green()
        self.thread.append(trusted(existing))
        self.assertEqual(self.cli("FIX", self.open_legacy_reviewer())[0], 0)
        result = self.ticks()
        self.settled(state="ci_green", fix_rounds=0)
        self.assertIn("disagree", result["decisions"][0]["reason"])
        self.assertEqual((self.coders(), self.bodies(), len(self.thread)), ([], [], 1))
        self.comment.assert_not_called()

    def test_a_late_legacy_fix_whose_findings_differ_from_a_trusted_fix_holds_for_a_decision(self):
        self.disagree(f"REVIEW VERDICT: FIX {SHA}\nTier: normal\n\n1. Another finding.")

    def test_a_disagreement_hold_clears_and_routes_once_the_comments_agree(self):
        self.disagree(READY)
        self.thread.clear()
        self.ticks()
        self.assertEqual((self.ticket().blocked, self.ticket().fix_rounds, self.reviewers()), (None, 1, []))
        self.comment.assert_called_once()

    def test_a_public_legacy_verdict_after_green_settles_before_any_reviewer_starts(self):
        self.handed_off_green()
        self.thread.append(trusted(READY))
        self.ticks()
        self.settled(state="push", fix_rounds=0)
        self.comment.assert_not_called()

    def test_a_published_pending_verdict_is_reconciled_with_comments_at_green(self):
        self.push()
        self.assertEqual(self.cli("FIX", self.open_legacy_reviewer())[0], 0)
        self.check()
        self.comment.assert_called_once()
        self.thread.append(trusted(READY))
        self.runs(run(conclusion="success"))
        self.ticks()
        self.settled(state="ci_green", fix_rounds=0)
        self.assertIn("disagree", self.ticket().blocked)

    def test_a_late_verdict_reuses_an_agreeing_legacy_comment_without_a_tier_line(self):
        self.handed_off_green()
        session = self.open_legacy_reviewer()
        self.thread.append(trusted(f"REVIEW VERDICT: FIX {SHA}\n\n{FINDING}"))
        self.assertEqual(self.cli("FIX", session)[0], 0)
        self.ticks()
        self.comment.assert_not_called()
        self.assertEqual((self.ticket().fix_rounds, self.reviewers(), self.bodies()), (1, [], []))
        with open_project(self.project.database) as store:
            self.assertEqual(store.canonical_verdict(REPO, 1, SHA).url, "https://github.test/c/legacy")

    def test_a_late_legacy_verdict_for_an_older_head_settles_nothing(self):
        self.handed_off_green()
        self.assertEqual(self.cli("PUSH", self.open_legacy_reviewer(NEXT), "Ready.")[0], 0)
        self.check()
        self.assertEqual((self.recorded(), len(self.reviewers()), self.ticket().state), ([], 1, "reviewing"))
