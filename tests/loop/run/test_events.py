from collections import Counter
from dataclasses import replace
from unittest.mock import patch

from fleet.loop.run import Loop
from fleet.loop.run.jobs import retry_delay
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

    def recover_account(self):
        self.usage("acct-plus", "acct-spare")
        self.check()
        self.assertIn("ctx_2", self.requests())
        self.clock.now += 1
        self.usage("acct-plus", "acct-spare", session=50)

    def resume_targets(self):
        return [fields["terminal"] for name, fields in self.orcas["mac"].calls
                if name == "send_text" and "carry on working" in fields["text"]]

    def assert_resume_retries_once(self):
        self.assertIn("ctx_2", self.requests())
        self.assertEqual(self.resume_targets(), [])
        self.check()
        self.check()
        self.assertEqual(self.resume_targets(), ["term_2"])
        self.assertEqual(self.requests(), {})

    def test_a_paused_loop_keeps_the_resume_pending_until_unpaused(self):
        self.recover_account()
        self.loop.paused = True
        self.check()
        self.loop.paused = False
        self.assert_resume_retries_once()

    def test_a_down_host_keeps_the_resume_pending_until_reachable(self):
        self.recover_account()
        self.loop.hosts_down.add("mac")
        self.orcas["mac"].down = True
        self.check()
        self.orcas["mac"].down = False
        self.loop.hosts_down.clear()
        self.assert_resume_retries_once()

    def test_a_missing_orca_host_keeps_the_resume_pending_until_configured(self):
        self.recover_account()
        orca = self.loop.orcas.pop("mac")
        self.check()
        self.loop.orcas["mac"] = orca
        self.assert_resume_retries_once()

    def test_a_failed_resume_send_is_retried(self):
        self.recover_account()
        with patch.object(self.orcas["mac"], "send_text", side_effect=OrcaError("send refused")) as send:
            self.check()
        send.assert_called_once()
        self.assertEqual(self.jobs.state(("resume", "ctx_2")), "waiting")
        self.clock.now += retry_delay(1)
        self.assert_resume_retries_once()

    def test_a_worker_waiting_on_a_question_is_resumed_after_the_answer(self):
        self.recover_account()
        with open_project(self.project.database) as store:
            self.assertTrue(store.open_question("msg_q", "ctx_2"))
        self.check()
        with open_project(self.project.database) as store:
            self.assertEqual(store.question_delivered("msg_q", "ctx_2"), 1)
        self.assert_resume_retries_once()

    def test_a_handoff_while_the_resume_is_pending_logs_moved(self):
        self.recover_account()
        self.loop.paused = True
        self.check()
        self.accept_handoff(self.leases()[1])
        self.orcas["mac"].harness["successor"] = LIVE
        self.loop.paused = False
        self.check()
        self.assertEqual(self.requests(), {})
        self.assertEqual(self.resume_targets(), [])
        self.assertEqual([row[2] for row in logged(self.project.database)], ["moved"])

    def test_an_account_over_its_threshold_again_needs_no_second_move_tell(self):
        self.recover_account()
        self.loop.paused = True
        self.check()
        self.clock.now += 1
        self.usage("acct-plus", "acct-spare")
        self.loop.paused = False
        self.check()
        tells = [fields["terminal"] for name, fields in self.orcas["mac"].calls
                 if name == "send_text" and "fleet handoff" in fields["text"]]
        self.assertEqual(tells, ["term_2"])
        self.assertEqual(self.resume_targets(), [])
        self.assertIn("ctx_2", self.requests())
