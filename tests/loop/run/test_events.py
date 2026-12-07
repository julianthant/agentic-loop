from collections import Counter
from dataclasses import replace
from unittest.mock import patch

from fleet.loop.run import Loop
from fleet.loop.run.tells import tell_to_hand_off
from fleet.orca import OrcaError
from fleet.store import open_project
from tests.store.test_events import logged

from . import test_switch, test_thresholds
from .support import MACHINE, LoopCase, quiet_pull, row
from .test_custody import LIVE


class LoopEventTest(LoopCase):
    usage = test_switch.SwitchTest.usage

    def kinds(self):
        return Counter((issue, role, kind) for issue, role, kind, *_ in logged(self.project.database))

    def test_a_switch_logs_switched_account_once_and_no_plain_restart(self):
        self.tracking.rows = [row(1, status="In Progress")]
        self.usage(**{"acct-mac": test_switch.FULL})
        self.open_lease(age=60)
        self.check()
        self.check()
        kinds = self.kinds()
        self.assertEqual((kinds[(1, "coder", "switched_account")], kinds[(1, "coder", "restarted")]), (1, 0))
        [switched] = [entry for entry in logged(self.project.database) if entry[2] == "switched_account"]
        self.assertEqual(switched[4], "acct-mac-2")
        self.assertTrue(switched[6].startswith("from acct-mac: "), switched[6])


class MoveEventTest(LoopCase):
    def setUp(self):
        super().setUp()
        self.restart_loop()
        self.tracking.rows = [row(1, status="In Progress"), row(2, status="In Progress")]
        self.lease(1, age=300)
        self.lease(2, age=60)
        self.orcas["mac"].harness.update({"ctx_1": LIVE, "ctx_2": LIVE})

    usage = test_thresholds.ThresholdMoveTests.usage
    lease = test_thresholds.ThresholdMoveTests.lease

    def restart_loop(self):
        self.loop = Loop([self.project], self.tracking, self.orcas, self.accounts,
                         {**MACHINE, "limits": test_thresholds.LIMITS}, run="run_fleet", clock=self.clock,
                         jobs=self.jobs, log=self.logs.append, read_usage=self.read_usage, pull=quiet_pull)

    def requests(self):
        with open_project(self.project.database) as store:
            return store.move_requests()

    def test_repeated_move_notices_log_nothing_until_the_handoff_and_keep_one_request(self):
        self.usage("acct-plus")
        self.check()
        self.usage("acct-plus", "acct-spare")
        self.check()
        self.restart_loop()
        self.check()
        self.assertEqual(logged(self.project.database), [])
        self.assertEqual(self.requests(), {"ctx_2": "acct-plus: one session at 5-hour 87% >= 85%"})

    def accept_handoff(self, lease):
        former = lease.session
        successor = replace(former, dispatch="successor", terminal="successor-pane")
        with open_project(self.project.database) as store:
            store.replace_session(lease.issue, lease.role, successor, previously=former, log="handed_off")

    def test_a_handoff_can_complete_during_the_move_tell(self):
        lease = self.leases()[1]
        with patch.object(self.orcas["mac"], "send_text", side_effect=lambda *_: self.accept_handoff(lease)):
            tell_to_hand_off(self.orcas["mac"], lease, "move to another seat", database=self.project.database)
        self.assertEqual(self.requests(), {})
        self.assertEqual([row[2] for row in logged(self.project.database)], ["moved"])

    def test_a_refused_move_tell_leaves_no_request(self):
        lease = self.leases()[1]
        with patch.object(self.orcas["mac"], "send_text", side_effect=OrcaError("send refused")), \
                self.assertRaises(OrcaError):
            tell_to_hand_off(self.orcas["mac"], lease, "move to another seat", database=self.project.database)
        self.assertEqual(self.requests(), {})

    def test_a_stale_session_does_not_receive_a_move_tell(self):
        lease = self.leases()[1]
        self.accept_handoff(lease)
        with patch.object(self.orcas["mac"], "send_text") as send_text:
            tell_to_hand_off(self.orcas["mac"], lease, "move to another seat", database=self.project.database)
        send_text.assert_not_called()
        self.assertEqual(self.requests(), {})

    def test_a_restarted_loop_clears_a_move_when_the_account_recovers(self):
        self.usage("acct-plus")
        self.check()
        self.assertTrue(self.requests())
        self.restart_loop()
        self.clock.now += 1
        self.usage("acct-plus", session=50)
        self.assertEqual(self.check()["over_threshold"], [])
        self.assertEqual(self.requests(), {})
        self.accept_handoff(self.leases()[1])
        self.assertEqual([row[2] for row in logged(self.project.database)], ["handed_off"])
