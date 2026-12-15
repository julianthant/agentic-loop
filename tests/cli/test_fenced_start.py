import os
from time import time
from unittest.mock import patch

from fleet.config.machine import load_machine
from fleet.loop.run import Loop, Project
from fleet.loop.run.jobs import Jobs
from fleet.orca import OrcaError
from fleet.store import open_project
from tests.cli.controls_support import REPO, ControlsCase
from tests.loop.run.support import drain_relays, quiet_pull, row

NO_SUCCESSOR = "the incumbent session is stopped and no successor started; the loop restarts the ticket"
UNCONFIRMED = "the incumbent session is stopped and its successor's start is unconfirmed; a retry joins that start"


class FencedStartTest(ControlsCase):
    def setUp(self):
        super().setUp()
        self.tracking.rows = [row(7)]
        self.allow_successor()
        self.enterContext(patch.dict(os.environ, {"FLEET_DISPATCH_ID": "ctx_orchestrator"}))
        self.assertEqual(self.fleet("start", "7")[0], 0)
        [self.old] = self.leases()

    def handoff(self):
        path = self.root.parent / "handoff.md"
        path.write_text("next: push the fix\n", encoding="utf-8")
        return self.fleet("handoff", "--file", str(path), "--issue", "7", "--role", "coder",
                          "--dispatch", self.old.session.dispatch)

    def restart(self):
        return self.fleet("restart", "7")

    def fail_during_preparation(self, target):
        def fail(*args):
            self.assertEqual(self.live_workers(), [])
            error = OrcaError("start_worker failed")
            error.refused = True
            raise error

        return patch(target, side_effect=fail)

    def refuse_after_the_reservation(self):
        def refuse(**fields):
            fields["before_start"]()
            error = OrcaError("start_worker failed")
            error.refused = True
            raise error

        return patch.object(self.orca, "start_worker", side_effect=refuse)

    def lose_the_reply(self):
        start = self.orca.start_worker

        def lose(**fields):
            start(**fields)
            raise OrcaError("reply lost", code="runtime_timeout")

        return patch.object(self.orca, "start_worker", side_effect=lose)

    def check_loop_restarts(self, command, failure):
        with failure():
            code, out, err = command()
        self.assertEqual((code, out), (1, ""))
        self.assertIn("start_worker failed", err)
        self.assertIn(NO_SUCCESSOR, err)
        self.assertEqual(self.live_workers(), [])
        [lease] = self.leases()
        self.assertEqual(lease.session, self.old.session)
        self.assertTrue(lease.exited)
        with open_project(self.database) as store:
            self.assertIsNone(store.replacement_request(self.old.session.dispatch))
        self.assertTrue(self.accounts.check_state("loop")["pending"])

        jobs = Jobs()
        project = Project(REPO, self.root, self.database, "main", {"mac": str(self.root)})
        loop = Loop([project], self.tracking, {"mac": self.orca}, self.accounts,
                    load_machine() | {"paused": False}, run="run_fleet", clock=time, jobs=jobs,
                    read_usage=lambda: None, pull=quiet_pull)
        loop.check()
        jobs.wait(5)
        drain_relays()
        [worker] = self.live_workers()
        [lease] = self.leases()
        self.assertEqual(lease.session.dispatch, worker["dispatchId"])
        self.assertFalse(lease.exited)

    def check_retry_joins(self, command):
        with self.lose_the_reply():
            code, _, err = command()
        self.assertEqual(code, 1)
        self.assertIn(UNCONFIRMED, err)
        [successor] = self.live_workers()
        [lease] = self.leases()
        self.assertEqual(lease.session, self.old.session)
        self.assertFalse(lease.exited)
        code, _, err = command()
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(self.live_workers(), [successor])
        self.assertEqual(self.leases()[0].session.dispatch, successor["dispatchId"])

    def test_a_handoff_start_that_fails_after_the_stop_is_restarted_by_the_loop(self):
        self.check_loop_restarts(self.handoff, lambda: self.fail_during_preparation("fleet.cli.handoff.worktree_head"))

    def test_a_restart_start_that_fails_after_the_stop_is_restarted_by_the_loop(self):
        self.check_loop_restarts(self.restart, lambda: self.fail_during_preparation("fleet.loop.run.actions.worktree_head"))

    def test_a_handoff_start_refused_after_its_reservation_is_restarted_by_the_loop(self):
        self.check_loop_restarts(self.handoff, self.refuse_after_the_reservation)

    def test_a_restart_start_refused_after_its_reservation_is_restarted_by_the_loop(self):
        self.check_loop_restarts(self.restart, self.refuse_after_the_reservation)

    def test_a_handoff_retry_joins_the_start_whose_reply_was_lost(self):
        self.check_retry_joins(self.handoff)

    def test_a_restart_retry_joins_the_start_whose_reply_was_lost(self):
        self.check_retry_joins(self.restart)

    def test_a_failure_that_stops_nothing_reports_no_stop(self):
        for command in (self.handoff, self.restart):
            with self.subTest(command=command.__name__):
                self.orca.fail_next("start_worker")
                code, _, err = command()
                self.assertEqual(code, 1)
                self.assertNotIn("incumbent session", err)
                self.assertEqual(len(self.live_workers()), 1)
                self.assertFalse(self.leases()[0].exited)
