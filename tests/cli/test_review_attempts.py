from unittest.mock import patch

from fleet.orca import OrcaError
from fleet.orca.worker_environment import write_environment
from tests.cli.test_review import SHA, CommandCase


class ReviewAttemptCommandTest(CommandCase):
    def test_overlapping_start_is_refused_while_the_first_start_binds(self):
        second = []

        def publish(accounts, terminal, values):
            self.assertEqual(self.tracking.lease("reviewer")["session"]["terminal"], terminal)
            write_environment(accounts, terminal, values)
            second.append(self.invoke("review", SHA))

        with patch("fleet.orca.worker_environment.write_environment", side_effect=publish):
            code, output = self.invoke("review", SHA)
        self.assertEqual(code, 0, output)
        [(loser, reason)] = second
        self.assertNotEqual(loser, 0)
        self.assertIn("reviewer start already in progress", reason)
        self.assertEqual(len(self.orca.starts), 1)
        self.assertEqual([row["role"] for row in self.tracking.leases].count("reviewer"), 1)

    def failing_start(self, *, refused, lands):
        original, failed = self.orca.start_worker, []

        def start(**launch):
            if failed:
                return original(**launch)
            failed.append(True)
            if lands:
                original(**launch)
            else:
                launch["before_start"]()
            error = OrcaError("start_worker failed", None if refused else "outcome_unknown")
            error.refused = refused
            raise error
        return patch.object(self.orca, "start_worker", side_effect=start)

    def test_a_proven_legacy_refusal_opens_no_reviewer_lease(self):
        with self.failing_start(refused=True, lands=False):
            code, output = self.invoke("review", SHA)
        self.assertNotEqual(code, 0, output)
        self.assertEqual(self.tracking.writes, [])
        self.assertIsNone(self.tracking.lease("reviewer"))

    def test_a_lost_legacy_start_reply_replays_the_request_and_binds_the_same_worker(self):
        with self.failing_start(refused=False, lands=True):
            self.assertNotEqual(self.invoke("review", SHA)[0], 0)
            code, output = self.invoke("review", SHA)
        self.assertEqual(code, 0, output)
        self.assertEqual(len({call["request"] for call in self.orca.starts}), 1)
        row = self.tracking.lease("reviewer")
        self.assertEqual(row["session"]["dispatch"], "ctx_reviewer1")
        [opened] = self.tracking.writes
        self.assertEqual((opened["action"], opened["role"]), ("open", "reviewer"))
        self.assertNotIn("attempt", opened)
