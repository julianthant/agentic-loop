from unittest.mock import patch

from fleet.loop.run import Loop
from fleet.loop.run.jobs import Jobs
from fleet.orca import OrcaError
from fleet.store import open_project, seats

from .support import REPO, quiet_pull
from .test_review_rounds import FINDING
from .test_verdict_settlement import POSTED, SHA, VerdictCase


class VerdictRecoveryTest(VerdictCase):
    def exited_reviewer(self, verdict):
        self.green()
        session = self.reviewer().session
        recorded = self.verdict(verdict)
        self.assertTrue(recorded["accepted"])
        self.assertIsNone(recorded["url"])
        self.orcas[session.host].stop_worker(session.dispatch, terminal=session.terminal)
        self.accounts.reservations(seats.record_exit, session.dispatch, self.clock())

    def test_restart_routes_the_recorded_fix_without_rechecking_the_confirmed_exit(self):
        self.loop.machine = {**self.loop.machine, "goal_first": ["codex"]}
        orca = self.orcas["mac"]
        start = orca.start_worker
        with patch.object(orca, "start_worker", side_effect=lambda **fields: start(**fields) | {"pane": "pane-1"}):
            self.exited_reviewer("FIX")
        self.jobs = Jobs(clock=self.clock)
        self.addCleanup(self.jobs.wait, 5)
        self.loop = Loop([self.project], self.tracking, self.orcas, self.accounts, self.loop.machine,
                         run=self.loop.run_id, clock=self.clock, jobs=self.jobs, log=self.logs.append,
                         read_usage=self.read_usage, pull=quiet_pull)
        call = orca.call

        def terminal_gone(*args, **kwargs):
            if args[:2] == ("terminal", "close"):
                raise OrcaError("reviewer terminal is gone", "terminal_not_found")
            if args[:2] == ("terminal", "list"):
                return {"terminals": [], "hostScope": {"hostIds": ["host-a"]}}
            return call(*args, **kwargs)

        with patch.object(orca, "call", side_effect=terminal_gone):
            self.check()
        self.comment.assert_called_once_with(REPO, 1, f"REVIEW VERDICT: FIX {SHA}\nTier: normal\n\n{FINDING}",
                                             by="Posted by Codex (reviewer)")
        self.assertEqual((self.ticket().state, self.ticket().fix_rounds, self.leases()), ("fix", 1, []))
        self.ticks()
        [coder] = self.coders()
        self.assertIn(FINDING, coder["brief"])
        self.assertEqual((self.ticket().state, self.ticket().fix_rounds), ("coding", 1))
        self.comment.assert_called_once()

    def test_recorded_push_routes_even_when_the_reviewers_host_is_unavailable(self):
        self.exited_reviewer("PUSH")
        with patch.dict(self.loop.orcas, clear=True):
            self.check()
        self.comment.assert_called_once_with(REPO, 1, f"REVIEW VERDICT: PUSH {SHA}\nTier: normal\n\n{FINDING}",
                                             by="Posted by Codex (reviewer)")
        self.assertEqual((self.ticket().state, self.leases()), ("push", []))

    def test_store_failure_before_the_post_is_visible_and_retried(self):
        self.exited_reviewer("FIX")
        with open_project(self.project.database) as store:
            store._connection.execute(
                "CREATE TRIGGER block_post BEFORE UPDATE OF post_started ON verdicts "
                "BEGIN SELECT RAISE(ABORT, 'database is locked'); END")
        with self.transport([POSTED]) as command:
            self.check()
            result = self.check()
            [failure] = [action for action in result["actions"] if action["issue"] == 1
                         and action["role"] == "reviewer" and action["state"].startswith("failed:")]
            self.assertIn("database is locked", failure["state"])
            command.assert_not_called()
            self.assertEqual((self.ticket().state, self.reviewer().stage), ("reviewing", "Verdict"))
            with open_project(self.project.database) as store:
                store._connection.execute("DROP TRIGGER block_post")
            self.clock.now += 61
            self.check()
        command.assert_called_once()
        self.assertEqual((self.ticket().state, self.ticket().fix_rounds, self.leases()), ("fix", 1, []))
