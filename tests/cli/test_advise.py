import os
import unittest
from contextlib import chdir, redirect_stderr
from datetime import datetime, timezone
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from fleet.cli import main
from fleet.cli.release import release_ticket
from fleet.loop.run.actions import worker_start_key
from fleet.orca import OrcaError
from fleet.orca.advisor import git
from fleet.store import LeaseSession, open_project
from fleet.store.accounts import AccountsStore
from tests.cli.test_review import SHA, CommandCase, comment, verdict
from tests.cli.test_verdict import FakeGitHub


class AdviseCase(CommandCase):
    def setUp(self):
        super().setUp()
        self.tracking.leases[0]["session"]["tier"] = "hard"
        self.github = FakeGitHub(self.tracking)
        self.root = Path(self.config).resolve()
        self.coder = self.root / "coder"
        self.coder.mkdir()
        git(self.coder, "init", "-b", "task/advice")
        git(self.coder, "config", "user.name", "Fleet tests")
        git(self.coder, "config", "user.email", "fixture")
        (self.coder / "evidence.txt").write_text("coder evidence", encoding="utf-8")
        git(self.coder, "add", "evidence.txt")
        git(self.coder, "commit", "-qm", "Coder head")
        self.head = git(self.coder, "rev-parse", "HEAD")
        self.checkout = self.root / "tickets/14/advisor"

    def advise(self, *argv, **session):
        with patch("fleet.cli.advise.GitHub", self.github), patch("fleet.cli.advise.worktree", return_value=self.coder):
            return self.invoke("advise", *argv, **session)

    def ask(self, reason="same failure after 3 fixes"):
        return self.advise(self.head, "--reason", reason)


class AdviseCommandTest(AdviseCase):
    def test_starts_a_read_only_top_advisor_in_its_own_lease_and_keeps_the_coder(self):
        code, output = self.ask()
        self.assertEqual(code, 0, output)
        [start] = self.orca.starts
        self.assertEqual((start["model"], start["title"]), ("claude-fable-5-2", "#14 advisor · claude-fable-5-2"))
        self.assertIn("same failure after 3 fixes", start["brief"])
        self.assertIn("Edit, commit, push, review and merge nothing", start["brief"])
        self.assertIn("gh pr checks", start["brief"])
        self.assertIn("fleet verdict DIAGNOSIS --round 1", start["brief"])
        self.assertIn("stay available", start["brief"])
        self.assertEqual(Path(start["worktree"]), self.checkout)
        self.assertEqual(git(self.checkout, "rev-parse", "--symbolic-full-name", "HEAD"), "HEAD")
        self.assertEqual(git(self.checkout, "rev-parse", "HEAD"), self.head)
        row = self.tracking.lease("advisor")
        self.assertEqual((row["stage"], row["session"]["tier"]), ("Advising", "top"))
        self.assertEqual(self.tracking.lease("coder")["session"]["tier"], "hard")
        self.assertIsNone(self.tracking.lease("reviewer"))
        self.assertEqual(self.github.posted[0][2].splitlines()[0], "Escalation 1: same failure after 3 fixes")
        self.assertIn({"dispatch": "ctx_coder", "terminal": "pane-coder"},
                      [write.get("spawned_by") for write in self.tracking.writes])

    def test_detached_commit_leaves_the_coder_branch_in_place_and_release_removes_it(self):
        self.assertEqual(self.ask()[0], 0)
        self.assertEqual((self.checkout / "evidence.txt").read_text(encoding="utf-8"), "coder evidence")
        git(self.checkout, "commit", "--allow-empty", "-qm", "Accidental advisor commit")
        self.assertNotEqual(git(self.checkout, "rev-parse", "HEAD"), self.head)
        self.assertEqual(git(self.coder, "rev-parse", "refs/heads/task/advice"), self.head)
        self.assertEqual(self.advise("--done")[0], 0)
        self.assertFalse(self.checkout.exists())
        self.assertNotIn(str(self.checkout), git(self.coder, "worktree", "list", "--porcelain"))

    def test_it_needs_no_green_ci_and_does_not_block_review(self):
        self.tracking.runs[1]["conclusion"] = "failure"
        self.assertEqual(self.ask("red CI")[0], 0)
        self.tracking.runs[1]["conclusion"] = "success"
        self.assertEqual(self.invoke("review", SHA)[0], 0)
        self.assertIsNotNone(self.tracking.lease("reviewer"))

    def test_normal_coder_gets_a_hard_advisor_without_changing_tier(self):
        self.tracking.leases[0]["session"]["tier"] = "normal"
        with patch("fleet.cli.advise.GitHub", self.github), chdir(self.coder):
            code, output = self.invoke("escalate", "14", "--reason", "same failure after several fixes")
        self.assertEqual(code, 0, output)
        self.assertEqual(self.tracking.lease("advisor")["session"]["tier"], "hard")
        coder = self.tracking.lease("coder")
        self.assertNotEqual(self.tracking.lease("advisor")["session"]["route"].split("/")[1], coder["session"]["route"].split("/")[1])
        self.assertEqual((coder["session"]["tier"], coder["escalations"], coder["restarts"]), ("normal", 1, 0))
        self.assertEqual(coder["escalation_reason"], "same failure after several fixes")
        self.assertEqual(self.invoke("escalate", "14", "--done")[0], 0)

    def test_advisor_skips_all_models_that_coded_the_ticket(self):
        coder = self.tracking.lease("coder")
        coder["session"]["tier"] = "normal"
        coder["coder_routes"] = ["claude/claude-opus-5-5/medium"]
        self.tracking.accounts.append(self.tracking.accounts[0] | {
            "key": {"host": "mac", "agent": "antigravity", "account": "ag1"},
        })

        code, output = self.ask()

        self.assertEqual(code, 0, output)
        self.assertEqual([start["model"] for start in self.orca.starts], ["gemini-4-neon-xhigh"])

    def test_review_hands_normal_off_after_one_fix_and_one_red_head_following_advice(self):
        coder = self.tracking.lease("coder")
        coder["session"]["tier"] = "normal"
        start = int(coder["started_at"])
        self.assertEqual(self.ask("stuck")[0], 0)
        self.tracking.comments.extend([
            comment("Diagnosis: round 1\nTier: hard\n\nFix the cause")
            | {"created_at": datetime.fromtimestamp(start + 1, timezone.utc).isoformat()},
            verdict("FIX", "b" * 40)
            | {"created_at": datetime.fromtimestamp(start + 2, timezone.utc).isoformat()},
        ])
        self.tracking.runs[2] = self.tracking.runs[1] | {
            "head_sha": "c" * 40, "head_branch": "task/14", "conclusion": "failure",
            "created_at": datetime.fromtimestamp(start + 3, timezone.utc).isoformat(),
        }
        self.tracking.heads["task/14"] = "c" * 40
        coder["restarts"] = 5
        write, start_worker = self.tracking.write, self.orca.start_worker

        def lose_launch_reply(**fields):
            start_worker(**fields)
            raise OrcaError("launch reply lost", code="runtime_timeout")

        def lose_promotion_reply(body):
            reply = write(body)
            if body["action"] == "promote":
                raise ConnectionError("reply lost")
            return reply

        with (patch("fleet.cli.promote.GitHub", self.github), chdir(self.coder),
              patch.object(self.tracking, "write", side_effect=lose_promotion_reply)):
            with patch.object(self.orca, "start_worker", side_effect=lose_launch_reply):
                code, output = self.invoke("review", "c" * 40)
            self.assertEqual(code, 1, output)
            self.assertIn("launch reply lost", output)
            self.assertEqual(coder["session"]["tier"], "normal")
            git(self.coder, "commit", "--allow-empty", "-qm", "Incumbent committed during promotion")
            code, output = self.invoke("review", "c" * 40)
        self.assertEqual(code, 0, output)
        self.assertEqual((coder["session"]["tier"], coder["escalations"], coder["restarts"]), ("hard", 2, 5))
        self.assertIn("full Diagnosis history", self.orca.starts[-1]["brief"])
        self.assertEqual(self.orca.starts[-1]["worktree"], str(self.coder))
        self.assertIsNone(self.tracking.lease("advisor"))
        self.assertIsNone(self.tracking.lease("reviewer"))
        self.assertIn("ctx_coder", self.orca.stopped)
        self.assertEqual(self.orca.starts[-2]["request"], self.orca.starts[-1]["request"])
        [promotion] = [body for body in self.tracking.writes if body.get("action") == "promote"]
        reservation = AccountsStore(self.root / "accounts.sqlite3").check_state(
            worker_start_key(self.orca.starts[-1]["request"]))["result"]
        self.assertEqual({name: value for name, value in reservation.items() if name == "base"}, {"base": None})
        self.assertNotIn("base", promotion)
        self.assertEqual(promotion["log"], {"kind": "handed_off", "text": "promoted to the hard tier"})

    def test_fix_ruling_ends_the_post_diagnosis_promotion_count(self):
        coder = self.tracking.lease("coder")
        coder["session"]["tier"] = "normal"
        self.assertEqual(self.ask()[0], 0)
        history = [
            comment("Diagnosis: round 1\nTier: hard\n\nCause"),
            verdict("FIX", "b" * 40),
            verdict("FIX", "c" * 40),
            comment("Ruling: address the review findings\nResets: FIX count"),
            verdict("FIX", "d" * 40),
            verdict("FIX", "e" * 40),
        ]
        self.tracking.comments.extend(
            row | {"created_at": datetime.fromtimestamp(coder["started_at"] + offset, timezone.utc).isoformat()}
            for offset, row in enumerate(history, start=1)
        )
        code, output = self.invoke("review", SHA)
        self.assertEqual(code, 0, output)
        self.assertEqual(coder["session"]["tier"], "normal")
        self.assertEqual(self.tracking.lease("reviewer")["commit"], SHA)

    def test_review_counts_retried_ci_and_fix_for_the_same_head_once(self):
        coder = self.tracking.lease("coder")
        coder["session"]["tier"] = "normal"
        now = datetime.fromtimestamp(coder["started_at"] + 1, timezone.utc).isoformat()
        self.assertEqual(self.ask()[0], 0)
        self.tracking.comments.extend([
            comment("Diagnosis: round 1\nTier: hard\n\nCause") | {"created_at": now},
            verdict("FIX", "b" * 40) | {"created_at": now},
        ])
        red = self.tracking.runs[1] | {"head_sha": "b" * 40, "head_branch": "task/14",
                                      "conclusion": "failure", "created_at": now}
        self.tracking.heads["task/14"] = "b" * 40
        self.tracking.runs.update({2: red, 3: red | {"run_attempt": 2}, 4: red | {
            "head_sha": "c" * 40, "head_branch": "task/other",
        }})
        code, output = self.invoke("review", SHA)
        self.assertEqual(code, 0, output)
        self.assertEqual((coder["session"]["tier"], coder["escalations"]), ("normal", 1))
        self.assertIsNotNone(self.tracking.lease("reviewer"))

    def test_green_head_supersedes_red_ci_on_earlier_heads_before_review(self):
        coder = self.tracking.lease("coder")
        coder["session"]["tier"] = "normal"
        now = datetime.fromtimestamp(coder["started_at"] + 1, timezone.utc).isoformat()
        self.assertEqual(self.ask()[0], 0)
        self.tracking.comments.append(comment("Diagnosis: round 1\nTier: hard\n\nCause") | {"created_at": now})
        run = self.tracking.runs[1] | {"head_branch": "task/14", "created_at": now}
        self.tracking.runs.update({
            1: run | {"run_number": 3},
            2: run | {"head_sha": "b" * 40, "conclusion": "failure"},
            3: run | {"head_sha": "c" * 40, "conclusion": "failure", "run_number": 2},
        })
        with patch("fleet.cli.promote.GitHub", self.github), chdir(self.coder):
            code, output = self.invoke("review", SHA)
        self.assertEqual(code, 0, output)
        self.assertEqual((coder["session"]["tier"], coder["escalations"]), ("normal", 1))
        self.assertEqual(self.tracking.lease("reviewer")["commit"], SHA)

    def test_lagging_branch_head_does_not_trigger_handoff_on_a_new_green_commit(self):
        coder = self.tracking.lease("coder")
        coder["session"]["tier"] = "normal"
        at = datetime.fromtimestamp(coder["started_at"] + 1, timezone.utc).isoformat()
        self.assertEqual(self.ask()[0], 0)
        self.tracking.comments.extend([
            comment("Diagnosis: round 1\nTier: hard\n\nCause") | {"created_at": at},
            verdict("FIX", "b" * 40) | {"created_at": at},
        ])
        self.tracking.heads["task/14"] = "c" * 40
        self.tracking.runs[2] = self.tracking.runs[1] | {
            "head_sha": "c" * 40, "head_branch": "task/14", "conclusion": "failure", "created_at": at,
        }
        with patch("fleet.cli.promote.GitHub", self.github), chdir(self.coder):
            code, output = self.invoke("review", SHA)
        self.assertEqual(code, 0, output)
        self.assertEqual((coder["session"]["tier"], coder["escalations"]), ("normal", 1))
        self.assertEqual(self.tracking.lease("reviewer")["commit"], SHA)

    def test_top_coder_cannot_start_an_advisor(self):
        self.tracking.leases[0]["session"]["tier"] = "top"
        self.assertEqual(self.ask()[0], 1)
        self.assertEqual((self.orca.starts, self.github.posted), ([], []))

    def test_only_the_coder_session_may_ask(self):
        self.assertEqual(self.advise(SHA, "--reason", "x", dispatch="ctx_other")[0], 1)
        self.assertEqual(self.orca.starts, [])

    def test_no_free_seat_prints_waiting_and_posts_nothing(self):
        for row in self.tracking.accounts:
            row["available"] = False
        code, output = self.ask()
        self.assertEqual(code, 75)
        self.assertIn("waiting:", output)
        self.assertEqual((self.orca.starts, self.github.posted, self.tracking.lease("advisor")), ([], [], None))

    def test_a_live_advisor_gets_the_follow_up_and_no_second_session(self):
        self.ask("first")
        code, output = self.ask("second")
        self.assertEqual(code, 0, output)
        self.assertEqual(len(self.orca.starts), 1)
        self.assertEqual([body.splitlines()[0] for _, _, body in self.github.posted],
                         ["Escalation 1: first", "Escalation 2: second"])
        [message] = self.orca.mail.values()
        self.assertEqual(message["to"], "pane-reviewer1")
        self.assertIn("Follow-up from the coder", message["subject"])
        self.assertIn("fleet verdict DIAGNOSIS --round 2", message["body"])

    def test_a_recently_idle_advisor_gets_the_follow_up(self):
        self.assertEqual(self.ask("first")[0], 0)
        row = self.tracking.lease("advisor")
        row["harness"] = {"turn": {"phase": "idle", "at": row["updated_at"], "tools": {}}}
        code, output = self.ask("second")
        self.assertEqual(code, 0, output)
        self.assertIn("advisor asked again", output)
        self.assertEqual(len(self.orca.starts), 1)

    def test_a_rerun_of_an_unanswered_request_posts_it_once(self):
        self.ask("same")
        self.tracking.lease("advisor")["updated_at"] = 0
        self.ask("same")
        self.assertEqual(len(self.github.posted), 1)
        self.assertEqual(self.tracking.lease("coder")["escalations"], 1)

    def test_a_dead_advisor_is_replaced_from_the_history(self):
        self.ask("first")
        self.tracking.lease("advisor")["updated_at"] = 0
        self.tracking.comments.append(comment("Diagnosis: round 1\nTier: top\n\ncause"))
        self.assertEqual(self.ask("second")[0], 0)
        self.assertEqual(len({s["request"] for s in self.orca.starts}), 2)
        self.assertEqual(len([r for r in self.tracking.leases if r["role"] == "advisor"]), 1)
        self.assertIn("every Escalation and Diagnosis comment", self.orca.starts[1]["brief"])

    def test_an_advisor_replacement_keeps_the_row_and_its_pending_delivery(self):
        self.ask("first")
        old = dict(self.tracking.lease("advisor")["session"])
        self.tracking.lease("advisor")["updated_at"] = 0
        del self.tracking.writes[:]
        self.assertEqual(self.ask("second")[0], 0)
        self.assertEqual([body["action"] for body in self.tracking.writes if body["role"] == "advisor"],
                         ["replace", "stage"])
        row = self.tracking.lease("advisor")
        self.assertNotEqual(row["session"]["dispatch"], old["dispatch"])
        self.assertEqual(row["stage"], "Advising")

    def test_release_advances_the_lifecycle_and_retry_joins_the_second_start(self):
        self.assertEqual(self.ask()[0], 0)
        self.assertEqual(self.advise("--done")[0], 0)
        start = self.orca.start_worker

        def lose_receipt(**kwargs):
            start(**kwargs)
            raise OrcaError("receipt lost")

        with patch.object(self.orca, "start_worker", side_effect=lose_receipt):
            self.assertEqual(self.ask()[0], 1)
        for row in self.tracking.accounts:
            row["available"] = False
        self.assertEqual(self.ask()[0], 0)
        first, second, retry = [s["request"] for s in self.orca.starts]
        self.assertNotEqual(first, second)
        self.assertEqual(second, retry)
        self.assertEqual([body.split(":", 1)[0] for _, _, body in self.github.posted],
                         ["Escalation 1", "Escalation 2"])

    def test_done_releases_the_lease_and_stops_the_advisor(self):
        self.ask()
        self.assertEqual(self.advise("--done")[0], 0)
        self.assertIsNone(self.tracking.lease("advisor"))
        self.assertEqual(self.orca.stopped, ["ctx_reviewer1"])
        self.assertIsNotNone(self.tracking.lease("coder"))

    def test_manual_ticket_release_tears_down_advisor_and_allows_advice_at_a_new_head(self):
        self.assertEqual(self.ask()[0], 0)
        db = self.root / "project.sqlite3"
        with open_project(db) as store:
            for row in self.tracking.leases:
                store.open_lease(14, row["role"], repository=row["repository"], stage=row["stage"],
                                 session=LeaseSession(**row["session"]))
        pending = self.checkout.with_name("advisor-start.json")
        pending.write_text('{"commit": "old"}', encoding="utf-8")
        tracker = Mock()
        tracker.issues.return_value = [{"number": 14, "state": "open", "title": "ticket"}]
        tracker.issue.return_value = {"number": 14, "comments": []}
        controls = SimpleNamespace(project=SimpleNamespace(repository=self.tracking.leases[0]["repository"], database=db),
                                   tracking=tracker, machine={"tiers": {}}, orca=Mock(return_value=self.orca))
        with patch("fleet.cli.release.GitHub", self.github), patch("fleet.cli.release.write_card", return_value=False):
            self.assertEqual(release_ticket(controls, 14, "Hold this ticket", "orchestrator-14")["released"], ["advisor", "coder"])
        self.assertFalse(self.checkout.exists())
        self.assertFalse(pending.exists())
        self.assertEqual(self.orca.stopped, ["ctx_reviewer1", "ctx_coder"])
        with open_project(db) as store:
            self.assertEqual(store.list_leases(), [])

        self.tracking.leases.remove(self.tracking.lease("advisor"))
        git(self.coder, "commit", "--allow-empty", "-qm", "New coder head")
        self.head = git(self.coder, "rev-parse", "HEAD")
        code, output = self.ask()
        self.assertEqual(code, 0, output)
        self.assertEqual(git(self.checkout, "rev-parse", "HEAD"), self.head)
        self.assertEqual(len(self.orca.starts), 2)

    def test_advisor_release_keeps_its_handle_until_orca_confirms_stop(self):
        self.assertEqual(self.ask()[0], 0)
        with patch.object(self.orca, "stop_worker", side_effect=OrcaError("runtime unavailable")):
            code, output = self.advise("--done")
        self.assertEqual(code, 1, output)
        self.assertIn("runtime unavailable", output)
        self.assertIsNotNone(self.tracking.lease("advisor"))
        self.assertTrue(self.checkout.is_dir())
        self.assertEqual(self.advise("--done")[0], 0)
        self.assertIsNone(self.tracking.lease("advisor"))
        self.assertFalse(self.checkout.exists())

    def test_an_advisor_cannot_write_the_ticket_through_track(self):
        code, output = self.invoke("track", "--state", "x", "--step", "y", "--role", "advisor")
        self.assertEqual(code, 1)
        self.assertIn("read-only", output)
        self.assertEqual(self.tracking.writes, [])

    def test_guard_uses_the_checkout_and_allows_the_advisors_heartbeat(self):
        self.assertEqual(self.ask()[0], 0)
        row = self.tracking.lease("advisor")
        db = self.root / "project.sqlite3"
        with open_project(db, clock=lambda: 1) as store:
            store.open_lease(14, "advisor", repository=row["repository"], stage=row["stage"],
                             session=LeaseSession(**row["session"]))
        session = {"FLEET_DISPATCH_ID": "ctx_reviewer1", "ORCA_TERMINAL_HANDLE": "pane-reviewer1"}
        with chdir(self.checkout), patch.dict(os.environ, session, clear=True), redirect_stderr(StringIO()) as err:
            self.assertEqual(main(["status"]), 1)
            self.assertEqual(main(["track", "--role", "coder", "--repo", row["repository"], "--issue", "14",
                                   "--state", "x", "--step", "y"]), 1)
            self.assertEqual(main(["lease", "update", "--db", str(db), "--issue", "14", "--role", "coder"]), 1)
            self.assertEqual(main(["lease", "update", "--db", str(db), "--issue", "14", "--role", "advisor"]), 0)
        self.assertEqual(err.getvalue().count("an advisor is read-only"), 3)
        with open_project(db) as store:
            self.assertGreater(store.list_leases()[0].updated_at, 1)


if __name__ == "__main__":
    unittest.main()
