from fleet.store import events, open_project

from .support import LoopCase, row
from .test_harness import shown
from .test_run import HangingOrca


class ExitedCoderRestartTest(LoopCase):
    def setUp(self):
        super().setUp()
        self.tracking.rows = [row(status="In Progress")]
        self.orca = self.orcas["mac"]

    @staticmethod
    def restarts(result):
        return [action["state"] for action in result["actions"] if action["kind"] == "restart"]

    def test_confirmed_exit_replaces_a_recent_coder_in_one_check(self):
        self.open_lease(age=60)
        [old] = self.leases()
        with open_project(self.project.database, clock=self.clock) as store:
            store.update_lease(old.issue, old.role, dispatch=old.session.dispatch, terminal=old.session.terminal,
                               event={"kind": "prompt", "model": "gpt-sol", "session_id": "old"})
        self.orca.harness[old.session.dispatch] = {"worker": {"state": "stopped"}}
        events.confirm_exit(self.project.database, old.session.dispatch, self.clock.now)

        self.check()

        [worker] = self.orca.workers
        [new] = self.leases()
        self.assertEqual(new.session.dispatch, worker["dispatchId"])
        self.assertNotEqual(new.session.dispatch, old.session.dispatch)
        self.assertEqual(new.restarts, 1)

    def test_failed_restart_reports_its_error_and_retries_next_check(self):
        self.open_lease(age=16 * 60)
        self.orca.fail_next("ensure_worktree")
        self.check()
        self.assertEqual(self.orca.workers, [])

        states = self.restarts(self.check())

        self.assertTrue(any(state.startswith("failed: ") and "ensure_worktree failed" in state
                            for state in states), states)
        [worker] = self.orca.workers
        self.assertEqual(self.leases()[0].session.dispatch, worker["dispatchId"])

    def test_restart_reports_started_only_after_a_launch_receipt(self):
        self.open_lease(age=16 * 60)
        orca = self.loop.orcas["mac"] = HangingOrca()
        self.addCleanup(orca.release.set)

        self.assertEqual(self.restarts(self.loop.check()), ["queued"])
        self.assertEqual(self.restarts(self.loop.check()), ["running"])
        self.assertEqual(orca.starts, {})

        orca.release.set()
        self.jobs.wait(5)
        self.assertEqual(self.restarts(self.check()), ["started"])
        [receipt] = orca.starts.values()
        self.assertEqual(self.leases()[0].session.dispatch, receipt["dispatch"])

    def test_liveness_skip_reports_its_reason_without_claiming_a_launch(self):
        self.open_lease(age=60)
        [old] = self.leases()
        with open_project(self.project.database) as store:
            store.record_harness(old, {"liveness": "exited", "observed_at": self.clock.now - 1})
        self.orca.harness[old.session.dispatch] = shown(self.clock)
        self.check()

        self.assertEqual(self.restarts(self.check()), ["skipped: worker is live or its exit is unconfirmed"])
        self.assertEqual(self.orca.starts, {})
        self.assertEqual(self.leases()[0].session, old.session)
