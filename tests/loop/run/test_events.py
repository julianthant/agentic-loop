from collections import Counter

from fleet.loop.run import Loop
from tests.store.test_events import outbox

from . import test_switch, test_thresholds
from .support import MACHINE, LoopCase, quiet_pull, row


class LoopEventTest(LoopCase):
    usage = test_switch.SwitchTest.usage

    def kinds(self):
        return Counter((issue, role, kind) for issue, role, kind, *_ in outbox(self.project.database))

    def test_a_switch_logs_switched_account_once_and_no_plain_restart(self):
        self.tracking.rows = [row(1, status="In Progress")]
        self.usage(**{"acct-mac": test_switch.FULL})
        self.open_lease(age=60)
        self.check()
        self.check()
        kinds = self.kinds()
        self.assertEqual((kinds[(1, "coder", "switched_account")], kinds[(1, "coder", "restarted")]), (1, 0))
        [switched] = [entry for entry in outbox(self.project.database) if entry[2] == "switched_account"]
        self.assertEqual(switched[4], "acct-mac-2")
        self.assertTrue(switched[6].startswith("from acct-mac: "), switched[6])


class MoveEventTest(LoopCase):
    def setUp(self):
        super().setUp()
        self.loop = Loop([self.project], self.tracking, self.orcas, self.accounts,
                         {**MACHINE, "limits": test_thresholds.LIMITS}, run="run_fleet", clock=self.clock,
                         jobs=self.jobs, log=self.logs.append, read_usage=self.read_usage, pull=quiet_pull)
        self.tracking.rows = [row(1, status="In Progress"), row(2, status="In Progress")]
        self.lease(1, age=300)
        self.lease(2, age=60)

    usage = test_thresholds.ThresholdMoveTests.usage
    lease = test_thresholds.ThresholdMoveTests.lease

    def test_a_move_logs_moved_once_when_a_seat_is_free(self):
        self.usage("acct-plus", "acct-spare")
        self.check()
        self.check()
        self.assertEqual([entry[:3] + entry[5:] for entry in outbox(self.project.database)],
                         [(2, "coder", "moved", "ctx_2", "acct-plus: one session at 5-hour 87% >= 85%")])

    def test_a_resting_session_logs_no_move_until_a_seat_frees(self):
        self.usage("acct-plus")
        self.check()
        self.assertEqual(outbox(self.project.database), [])
        self.usage("acct-plus", "acct-spare")
        self.check()
        self.assertEqual([entry[2] for entry in outbox(self.project.database)], ["moved"])
