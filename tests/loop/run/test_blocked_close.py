from dataclasses import replace
from unittest.mock import patch

from fleet.loop.run.custody import reconcile, stop_confirmed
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

        def check_stop(*args):
            reconcile(self.orcas, self.accounts, self.loop.machine["accounts"])
            remaining.extend(self.accounts.reservations(seats.replacements))
            return stop_confirmed(*args)

        with (patch("fleet.loop.run.reconcile", return_value=[]),
              patch("fleet.loop.run.rounds.stop_confirmed", side_effect=check_stop)):
            self.check()
        self.assertEqual(remaining, [prior])
        self.assertEqual(len(self.leases()), 1)
        reconcile(self.orcas, self.accounts, self.loop.machine["accounts"])
        self.assertEqual(self.accounts.reservations(seats.replacements), [])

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
