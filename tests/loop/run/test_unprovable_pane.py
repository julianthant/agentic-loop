from fleet.orca import Orca, OrcaError
from fleet.tracking.api import Tracking
from tests.orca.support import Runner, ok
from tests.orca.test_worker_start import fail, launch

from .support import MACHINE, REPO, LoopCase, LoopOrca


class LostReceipt(LoopOrca):
    lost = False
    failure = "listing"
    replies = ()
    close_attempts = 0

    def start_worker(self, **fields):
        if self.lost and self.replies:
            self.record("start_worker", request=fields["request"], operation=fields["operation"])
            account = ok({"codex": {"activeAccountId": fields["account"]}})
            runner = Runner(account, *self.replies)
            try:
                return Orca(runner).start_worker(**fields)
            finally:
                self.close_attempts += sum(args[1:3] == ["terminal", "close"] for args in runner.calls)
        started = super().start_worker(**fields)
        if not self.lost:
            self.lost = True
            raise OrcaError("lost launch response")
        if self.failure == "launch":
            raise OrcaError("stale launch handle", "terminal_handle_stale")
        return started

    def show_terminal(self, terminal, *, timeout):
        if self.failure == "timeout":
            return Orca(Runner(TimeoutError("timed out"))).show_terminal(terminal, timeout=timeout)
        if self.failure == "runtime_timeout":
            return Orca(Runner(fail("runtime_timeout"))).show_terminal(terminal, timeout=timeout)
        if self.failure == "connection":
            return {"terminal": {}}
        raise OrcaError("stale handle", "terminal_handle_stale")

    def call(self, *args, **options):
        if args[:2] == ("terminal", "list"):
            return {"hostScope": {"hostIds": []}, "terminals": []}
        return super().call(*args, **options)


class UnprovablePaneTest(LoopCase):
    orca_type = LostReceipt

    def test_three_uncertain_replays_hold_the_claim_with_one_stable_loop_decision(self):
        self.assert_bounded_replay()

    def test_stale_launch_without_a_receipt_stops_replaying(self):
        self.orcas["mac"].failure = "launch"
        self.assert_bounded_replay()

    def test_unconfirmed_connection_stops_replaying(self):
        self.orcas["mac"].failure = "connection"
        self.assert_bounded_replay()

    def test_show_timeout_stops_replaying(self):
        self.orcas["mac"].failure = "timeout"
        self.assert_bounded_replay()

    def test_show_runtime_timeout_stops_replaying(self):
        self.orcas["mac"].failure = "runtime_timeout"
        self.assert_bounded_replay()

    def test_launch_without_a_handle_stops_replaying(self):
        self.orcas["mac"].replies = (ok({"outcome": {"kind": "terminal"}}),)
        self.assert_bounded_replay()

    def test_unconfirmed_prompt_close_stops_replaying(self):
        self.orcas["mac"].replies = (launch("unconfirmed", host="local"), fail("terminal_stop_unverifiable"))
        self.assert_bounded_replay()
        self.assertEqual(self.orcas["mac"].close_attempts, 1)

    def test_unconfirmed_prompt_close_listing_timeout_stops_replaying(self):
        self.orcas["mac"].replies = (launch("unconfirmed", host="local"), fail("terminal_handle_stale"),
                                     TimeoutError("timed out"))
        self.assert_bounded_replay()

    def assert_bounded_replay(self):
        self.loop.machine = {**MACHINE, "goal_first": ["codex"]}
        api = Tracking({}, None, accounts_database=self.accounts.path)
        orca = self.orcas["mac"]
        for delay in (61, 121, 241, 481):
            self.assertEqual(self.check()["decisions"], [])
            self.clock.now += delay
        [request] = orca.starts
        claim = self.tracking.rows[0]["card"]["agent"]["text"]
        self.assertTrue(claim.startswith("claim "))
        decisions = []
        for _ in range(3):
            self.clock.now += 901
            self.check()
            [flag] = api.read("loop", None, None)["result"]["decisions"]
            self.assertEqual((flag["repository"], flag["issue"]), (REPO, 1))
            self.assertIn(request, flag["reason"])
            self.assertIn("pane", flag["reason"])
            decisions.append(flag)
        self.assertEqual(decisions, [decisions[0]] * 3)
        starts = [fields for name, fields in orca.calls if name == "start_worker"]
        self.assertEqual(len(starts), 4)
        self.assertEqual({row["request"] for row in starts}, {request})
        self.assertEqual({row["operation"] for row in starts}, {starts[0]["operation"]})
        self.assertEqual(self.tracking.rows[0]["card"]["agent"]["text"], claim)
        self.assertEqual(len(orca.workers), 1)
        self.assertEqual(self.leases(), [])
        self.tracking.rows[0]["state"] = "closed"
        self.assertEqual(self.check()["decisions"], [])
