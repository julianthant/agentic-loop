import unittest
from unittest.mock import patch

from fleet.orca import OrcaError
from tests.cli.test_review import SHA, CommandCase, comment
from tests.cli.test_verdict import FakeGitHub


class AdviseCase(CommandCase):
    def setUp(self):
        super().setUp()
        self.tracking.leases[0]["session"]["tier"] = "hard"
        self.github = FakeGitHub(self.tracking)

    def advise(self, *argv, **session):
        with patch("fleet.cli.advise.GitHub", self.github):
            return self.invoke("advise", *argv, **session)

    def ask(self, reason="same failure after 3 fixes"):
        return self.advise(SHA, "--reason", reason)


class AdviseCommandTest(AdviseCase):
    def test_starts_a_read_only_top_advisor_in_its_own_lease_and_keeps_the_coder(self):
        code, output = self.ask()
        self.assertEqual(code, 0, output)
        [start] = self.orca.starts
        self.assertEqual((start["model"], start["title"]), ("claude-fable-5-2", "#14 advisor · claude-fable-5-2"))
        self.assertIn("same failure after 3 fixes", start["brief"])
        self.assertIn("Edit, commit, push, review and merge nothing", start["brief"])
        self.assertIn("gh pr checks", start["brief"])
        self.assertIn("fleet verdict DIAGNOSIS", start["brief"])
        self.assertIn("stay available", start["brief"])
        row = self.tracking.lease("advisor")
        self.assertEqual((row["stage"], row["session"]["tier"]), ("Advising", "top"))
        self.assertEqual(self.tracking.lease("coder")["session"]["tier"], "hard")
        self.assertIsNone(self.tracking.lease("reviewer"))
        self.assertEqual(self.github.posted[0][2].splitlines()[0], "Escalation 1: same failure after 3 fixes")

    def test_it_needs_no_green_ci_and_does_not_block_review(self):
        self.tracking.runs[1]["conclusion"] = "failure"
        self.assertEqual(self.ask("red CI")[0], 0)
        self.tracking.runs[1]["conclusion"] = "success"
        self.assertEqual(self.invoke("review", SHA)[0], 0)
        self.assertIsNotNone(self.tracking.lease("reviewer"))

    def test_normal_coder_gets_a_hard_advisor_without_changing_tier(self):
        self.tracking.leases[0]["session"]["tier"] = "normal"
        code, output = self.ask()
        self.assertEqual(code, 0, output)
        self.assertEqual(self.tracking.lease("advisor")["session"]["tier"], "hard")
        self.assertEqual(self.tracking.lease("coder")["session"]["tier"], "normal")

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
        [(terminal, text)] = self.orca.sent
        self.assertEqual(terminal, "pane-reviewer1")
        self.assertIn("Follow-up from the coder", text)

    def test_a_rerun_of_an_unanswered_request_posts_it_once(self):
        self.ask("same")
        self.tracking.lease("advisor")["updated_at"] = 0
        self.ask("same")
        self.assertEqual(len(self.github.posted), 1)

    def test_a_dead_advisor_is_replaced_in_the_same_row_from_the_history(self):
        self.ask("first")
        self.tracking.lease("advisor")["updated_at"] = 0
        self.tracking.comments.append(comment("Diagnosis: round 1\nTier: top\n\ncause"))
        self.assertEqual(self.ask("second")[0], 0)
        self.assertEqual(len({s["request"] for s in self.orca.starts}), 2)
        self.assertEqual(len([r for r in self.tracking.leases if r["role"] == "advisor"]), 1)
        self.assertIn("every Escalation and Diagnosis comment", self.orca.starts[1]["brief"])

    def test_done_releases_the_lease_and_stops_the_advisor(self):
        self.ask()
        self.assertEqual(self.advise("--done")[0], 0)
        self.assertIsNone(self.tracking.lease("advisor"))
        self.assertEqual(self.orca.stopped, ["ctx_reviewer1"])
        self.assertIsNotNone(self.tracking.lease("coder"))

    def test_advisor_release_keeps_its_handle_until_orca_confirms_stop(self):
        self.assertEqual(self.ask()[0], 0)
        with patch.object(self.orca, "stop_worker", side_effect=OrcaError("runtime unavailable")):
            code, output = self.advise("--done")
        self.assertEqual(code, 1, output)
        self.assertIn("runtime unavailable", output)
        self.assertIsNotNone(self.tracking.lease("advisor"))
        self.assertEqual(self.advise("--done")[0], 0)
        self.assertIsNone(self.tracking.lease("advisor"))

    def test_an_advisor_cannot_write_the_ticket_through_track(self):
        code, output = self.invoke("track", "--state", "x", "--step", "y", "--role", "advisor")
        self.assertEqual(code, 1)
        self.assertIn("read-only", output)
        self.assertEqual(self.tracking.writes, [])


if __name__ == "__main__":
    unittest.main()
