from dataclasses import replace
from unittest.mock import patch

from fleet.store import open_project, seats
from fleet.tracking.api import Project, Tracking
from fleet.tracking.api.leases import write_lease

from .support import REPO
from .test_rounds import RoundCase


class BlockedCloseTest(RoundCase):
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
