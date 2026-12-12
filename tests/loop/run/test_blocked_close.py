from dataclasses import replace
from threading import Event
from unittest.mock import patch

from fleet.loop.run.custody import reconcile, replacement_lock, stop_confirmed
from fleet.orca import OrcaError
from fleet.store import open_project, seats
from fleet.tracking.api import Project, Tracking
from fleet.tracking.api.leases import write_lease

from .support import REPO, row
from .test_rounds import RoundCase


class BlockedCloseTest(RoundCase):
    def test_dependency_resume_excludes_seat_cleanup_until_the_stop_check_finishes(self):
        self.tracking.rows.append(row(2, status="In Progress") | {"state": "closed"})
        self.assertEqual(self.invoke("--blocked", "Waiting on: issue:2")[0], 0)
        [prior] = self.accounts.reservations(seats.replacements)
        remaining = []

        def check_stop(*args, **kwargs):
            reconcile(self.orcas, self.accounts, self.loop.machine["accounts"])
            remaining.extend(self.accounts.reservations(seats.replacements))
            return stop_confirmed(*args, **kwargs)

        with (patch("fleet.loop.run.reconcile", return_value=[]),
              patch("fleet.loop.run.rounds.stop_confirmed", side_effect=check_stop)):
            self.check()
        self.assertEqual(remaining, [prior])
        self.assertEqual(len(self.leases()), 1)
        reconcile(self.orcas, self.accounts, self.loop.machine["accounts"])
        self.assertEqual(self.accounts.reservations(seats.replacements), [])

    def test_resume_waits_for_tracking_to_finish_closing_the_departing_coder(self):
        self.tracking.rows.append(row(2, status="In Progress") | {"state": "closed"})
        orca = self.orcas["mac"]
        close = orca.close_terminal
        attempted = Event()
        excluded = []

        def resume_lock(*args):
            try:
                with replacement_lock(*args, blocking=False):
                    excluded.append(False)
            except BlockingIOError:
                excluded.append(True)
            attempted.set()
            return replacement_lock(*args)

        def during_close(terminal):
            self.loop.check()
            attempted.wait(5)
            close(terminal)

        with (patch("fleet.loop.run.rounds.replacement_lock", side_effect=resume_lock),
              patch.object(orca, "close_terminal", side_effect=during_close)):
            self.assertEqual(self.invoke("--blocked", "Waiting on: issue:2")[0], 0)
            self.jobs.wait(5)
        self.assertEqual(excluded, [True])
        self.assertEqual(len(self.leases()), 1)
        self.assertEqual(self.accounts.uncertain_launches(self.project.database), [])

    def test_confirmed_blocked_exit_survives_a_retained_worker_with_a_stale_handle(self):
        self.tracking.rows.append(row(2, status="In Progress") | {"state": "closed"})
        [lease] = self.leases()
        old = lease.session
        orca = self.orcas["mac"]
        self.assertEqual(self.invoke("--blocked", "Waiting on: issue:2")[0], 0)
        retained = {"worker": {"state": "stopped", "agentTerminalHandle": old.terminal}}
        with (patch.object(orca, "stop_target", return_value=retained),
              patch.object(orca, "stop_worker", side_effect=OrcaError("stale", "terminal_handle_stale")) as stop):
            self.check()
            stop.assert_not_called()
            self.assertEqual(len(self.leases()), 1)
            self.assertFalse(stop_confirmed(orca, self.accounts, old.dispatch, old.terminal, host="pc"))
            self.assertFalse(stop_confirmed(orca, self.accounts, old.dispatch, "other", host=old.host))

    def test_paired_done_checks_the_loop_hosts_other_projects_after_releasing(self):
        [lease] = self.leases()
        paired = replace(lease.session, host="pc")
        other = self.dir / "second.db"
        with open_project(self.project.database) as store:
            store.replace_session(1, "coder", paired)
        with open_project(other) as store:
            store.open_lease(2, "coder", repository=REPO, stage="Coding",
                             session=replace(paired, dispatch="ctx_new"))
        tracking = Tracking({REPO: Project(self.project.database)}, self.poller, accounts_database=self.accounts.path)
        self.accounts.reservations(seats.serve, [self.project.database, other])

        def complete(resource, body, **kwargs):
            return write_lease(tracking, REPO, 1, body)

        with patch("fleet.cli.done.api", complete), patch("fleet.loop.run.ownership.Orca") as call:
            code, output = self.invoke("--blocked", "Waiting for a decision")
        self.assertEqual(code, 0, output)
        self.assertEqual(self.leases(), [])
        call.assert_not_called()
        self.assertFalse(any(name == "close_terminal" for name, _ in self.orcas["mac"].calls))
        [entry] = self.accounts.uncertain_launches(self.project.database)
        self.assertIn("claim", entry["reason"])
