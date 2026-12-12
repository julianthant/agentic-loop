from threading import Event
from unittest.mock import patch

from fleet.orca import OrcaError
from fleet.store import open_project

from .support import row
from .test_blocked_first_screen import StuckCase


class BlockedPromptStopTest(StuckCase):
    def due(self):
        self.stuck()
        self.clock.now += 11 * 60
        self.seen()

    def stopped(self):
        return [fields["dispatch"] for name, fields in self.orcas["mac"].calls if name == "stop_worker"]

    def test_a_stop_waiting_on_orca_does_not_hold_the_scan(self):
        self.due()
        self.tracking.rows.append(row(2, body="Tier: normal\nKind: backend\nBranch: `task/b`"))
        entered, resume, finished = Event(), Event(), Event()
        stop = self.orcas["mac"].stop_worker

        def slow_stop(dispatch, *, terminal):
            entered.set()
            try:
                if not resume.wait(5):
                    raise AssertionError("the scan waited for Orca")
                return stop(dispatch, terminal=terminal)
            finally:
                finished.set()

        with patch.object(self.orcas["mac"], "stop_worker", slow_stop):
            try:
                result = self.loop.check()
                self.assertTrue(entered.wait(5))
                self.assertFalse(finished.is_set())
                self.assertTrue(any(a["issue"] == 2 and a["kind"] == "start" for a in result["actions"]))
            finally:
                resume.set()
                self.jobs.wait(5)
        self.assertIn("ctx_old_1", self.stopped())
        self.assertEqual(next(lease for lease in self.leases() if lease.issue == 1).session.dispatch, "ctx_old_1")

    def test_a_stop_failure_is_reported_and_retried_without_skipping_the_next_ticket(self):
        self.due()
        self.tracking.rows.append(row(2, body="Tier: normal\nKind: backend\nBranch: `task/b`"))

        refusal = OrcaError("Orca stop failed")
        refusal.refused = True
        with patch.object(self.orcas["mac"], "stop_worker", side_effect=refusal) as stop:
            result = self.check()
            stop.assert_called_once_with("ctx_old_1", terminal="term_old_1")

        self.assertTrue(any(a["issue"] == 2 and a["kind"] == "start" for a in result["actions"]))
        results = self.check()["actions"]
        self.assertTrue(any(a["issue"] == 1 and "Orca stop failed" in a["state"] for a in results))
        self.assertIn("ctx_old_1", self.stopped())
        self.assertEqual(len(self.blocked()), 1)

    def test_an_unexpected_stop_error_stays_held_across_startup_checks(self):
        self.due()
        with patch.object(self.orcas["mac"], "stop_worker", side_effect=RuntimeError("reply lost")) as stop:
            self.check()
            results = self.check()["actions"]
            self.assertTrue(any(a["issue"] == 1 and "reply lost" in a["state"] for a in results))
            stop.assert_called_once_with("ctx_old_1", terminal="term_old_1")
        [hold] = self.accounts.uncertain_launches(self.project.database)
        self.assertIn("unconfirmed", hold["reason"])

    def test_a_first_turn_between_detection_and_switch_admission_cancels_the_stop(self):
        self.due()
        self.free_claude()
        lease = self.leases()[0]
        submit = self.jobs.submit

        def start_turn(key, work, **options):
            if key[:2] == (lease.repository, "restart"):
                now = self.clock.now
                with open_project(self.project.database) as store:
                    store.record_harness(lease, {
                        "observed_at": now, "turn": {"at": now, "phase": "generating", "tools": {}},
                    })
            return submit(key, work, **options)

        with patch.object(self.jobs, "submit", start_turn):
            self.check()
        self.check()

        self.assertEqual(self.stopped(), [])
        self.assertEqual([row.session for row in self.leases()], [lease.session])
        self.assertEqual(len(self.blocked()), 1)

    def test_a_fresh_operator_hold_cancels_a_queued_stop(self):
        self.due()
        fresh = self.tracking.fresh_issue

        def held(repo, issue):
            ticket = fresh(repo, issue)
            return ticket | {"card": ticket["card"] | {"stage": {"name": "Needs you"}}}

        with patch.object(self.tracking, "fresh_issue", held):
            self.check()

        [stop] = [a for a in self.jobs.take_results() if a["kind"] == "startup stop"]
        self.assertTrue(stop["state"].startswith("skipped:"))
        self.assertEqual(self.stopped(), [])
        self.assertEqual(self.leases()[0].session.dispatch, "ctx_old_1")
