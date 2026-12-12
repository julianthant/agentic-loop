from fleet.orca import OrcaError
from fleet.tracking.api import Tracking

from .support import MACHINE, REPO, LoopCase, LoopOrca


class LostReceipt(LoopOrca):
    def start_worker(self, **fields):
        started = super().start_worker(**fields)
        if len(self.workers) == 1 and not getattr(self, "lost", False):
            self.lost = True
            raise OrcaError("lost launch response")
        return started

    def show_terminal(self, terminal, *, timeout):
        raise OrcaError("stale handle", "terminal_handle_stale")

    def call(self, *args, **options):
        if args[:2] == ("terminal", "list"):
            return {"hostScope": {"hostIds": []}, "terminals": []}
        return super().call(*args, **options)


class UnprovablePaneTest(LoopCase):
    orca_type = LostReceipt

    def test_three_uncertain_replays_hold_the_claim_with_one_stable_loop_decision(self):
        self.loop.machine = {**MACHINE, "goal_first": ["codex"]}
        api = Tracking({}, None, accounts_database=self.accounts.path)
        orca = self.orcas["mac"]
        for delay in (61, 121, 241, 481):
            self.assertEqual(self.check()["decisions"], [])
            self.clock.now += delay
        [request] = orca.starts
        for _ in range(3):
            self.clock.now += 901
            self.check()
            [flag] = api.read("loop", None, None)["result"]["decisions"]
            self.assertEqual((flag["repository"], flag["issue"]), (REPO, 1))
            self.assertIn(request, flag["reason"])
            self.assertIn("pane", flag["reason"])
        self.assertEqual(sum(name == "start_worker" for name, _ in orca.calls), 4)
        self.assertEqual(len(orca.workers), 1)
        self.assertEqual(self.leases(), [])
        self.tracking.rows[0]["state"] = "closed"
        self.assertEqual(self.check()["decisions"], [])
