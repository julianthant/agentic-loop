from time import time

from fleet.config.machine import load_machine
from fleet.loop.run import Loop, Project
from fleet.loop.run.actions import Seat, launch_with_base
from fleet.loop.run.custody import saved_intent
from fleet.loop.run.jobs import Jobs
from fleet.store import open_project
from tests.cli.controls_support import REPO, SOL, ControlsCase
from tests.loop.run.support import drain_relays, quiet_pull


class RestartResidueTest(ControlsCase):
    def strand_handoff(self):
        self.assertEqual(self.fleet("start", "7")[0], 0)
        [old] = self.leases()
        self.orca.stop_worker(old.session.dispatch, terminal=old.session.terminal)
        self.orca.harness[old.session.dispatch] = {
            "terminalResource": {"terminalHandle": old.session.terminal},
            "terminal": {"connected": False},
            "projection": {"liveness": {"verdict": "exited"}},
        }
        request = f"fleet:{REPO}#7:coder:handoff:{old.session.dispatch}"
        with open_project(self.database) as store:
            store.hold_answer("q7", old.session.dispatch, "Keep this answer.")
            store.freeze_brief(old, request)

        def interrupted():
            raise RuntimeError("launcher stopped before Orca")

        machine = load_machine()
        seat = Seat("mac", "acct-claude", machine["tiers"]["normal"][1], "normal")
        with self.assertRaisesRegex(RuntimeError, "launcher stopped before Orca"):
            launch_with_base(self.orca, self.accounts, machine, seat, run="run_fleet",
                             worktree=self.orca.worktrees["task/a"], brief="Continue.", title="coder",
                             request=request, prepare=interrupted, occupant=(str(self.database), 7, "coder"))
        self.assertTrue(saved_intent(self.accounts, request)["prepare_base"])
        return old, request

    def test_one_waiting_check_releases_a_stranded_handoff_without_losing_the_answer(self):
        old, request = self.strand_handoff()
        machine = load_machine() | {"limits": {"acct-codex": {"sessions": 0}, "acct-claude": {"sessions": 0}}}
        project = Project(REPO, self.root, self.database, "main", {"mac": str(self.root)})
        jobs = Jobs()
        loop = Loop([project], self.tracking, {"mac": self.orca}, self.accounts, machine,
                    run="run_fleet", clock=time, jobs=jobs, pull=quiet_pull)
        loop.check()
        jobs.wait(5)
        drain_relays()
        self.assertIsNone(saved_intent(self.accounts, request))
        with open_project(self.database) as store:
            self.assertEqual(store.freeze_brief(old, "test-next-attempt"), [("q7", "Keep this answer.")])

    def test_fleet_restart_recovers_a_stranded_handoff_and_carries_the_saved_answer(self):
        old, request = self.strand_handoff()
        code, _, error = self.fleet("restart", "7")
        self.assertEqual((code, error), (0, ""))
        self.assertIsNone(saved_intent(self.accounts, request))
        [successor] = self.leases()
        self.assertEqual((successor.restarts, successor.session.route), (1, SOL))
        self.assertNotEqual(successor.session.dispatch, old.session.dispatch)
        self.assertIn("Keep this answer.", self.starts()[-1]["brief"])
