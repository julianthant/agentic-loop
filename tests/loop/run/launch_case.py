from dataclasses import replace

from fleet.loop.run import actions
from fleet.loop.run.custody import reconcile
from fleet.orca.worker_environment import lease_environment
from fleet.store import open_project
from fleet.tracking.api import Tracking

from .support import MACHINE, REPO, ROUTE, LoopCase, row


class LaunchCase(LoopCase):
    def setUp(self):
        super().setUp()
        self.tracking.rows = [row(status="In Progress")]
        self.open_lease(age=10)
        [self.owner] = self.leases()
        self.orca = self.orcas["mac"]
        self.db = self.project.database
        self.seat = actions.Seat("mac", "acct-mac", ROUTE, "normal")
        self.values = lease_environment(REPO, 1, "coder", self.db)

    def revoke(self, session, *, reclaim=False):
        with open_project(self.db) as other:
            self.assertTrue(other.delete_lease(1, "coder", session=session))
            if reclaim:
                other.open_lease(1, "coder", repository=REPO, stage="Coding",
                                 session=replace(session, dispatch="ctx_new", terminal="term_new"))

    def launch(self, machine=MACHINE):
        with open_project(self.db) as store:
            store.freeze_brief(self.owner, "replace")
        return actions.launch_worker(
            self.orca, self.accounts, machine, self.seat, run="run_fleet", worktree="/w", brief="frozen",
            title="coder", request="replace", occupant=(str(self.db), 1, "coder"), environment=self.values,
            frozen_dispatch=self.owner.session.dispatch, restart=True)

    def reported(self):
        reconcile(self.orcas, self.accounts, MACHINE["accounts"])
        self.loop.paused = True
        self.check()
        api = Tracking({}, None, accounts_database=self.accounts.path)
        [entry] = api.read("loop", None, None)["result"]["uncertain_replacements"]
        self.assertEqual((entry["repository"], entry["issue"], entry["host"]), (REPO, 1, "mac"))
        return entry
