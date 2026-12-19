import json
import unittest
from dataclasses import replace

from fleet.loop.decide import liveness_action
from fleet.loop.run import Loop
from fleet.loop.run.harness import HUNG_PROMPT, interrupt
from fleet.orca import OrcaError
from fleet.orca.lease_hook import lifecycle_event
from fleet.store import LeaseSession, events, open_project

from .support import MACHINE, REPO, ROUTE, LoopCase, quiet_pull
from .test_rounds import RoundCase, run


def shown(clock, verdict="live", activity="working", output_ago=20):
    return {"dispatch": {"progressUpdatedAt": None},
            "projection": {"liveness": {"verdict": verdict}, "stage": {"activity": activity},
                           "resource": {"terminalState": "active"}},
            "terminal": {"connected": True, "lastOutputAt": (clock.now - output_ago) * 1000, "agentWait": None}}


class HarnessLivenessTest(LoopCase):
    def sent(self, name):
        return [fields for called, fields in self.orcas["mac"].calls if called == name]

    def start_tool(self, age, timeout):
        with open_project(self.project.database, clock=lambda: self.clock.now - age) as store:
            store.update_lease(1, "coder", dispatch="ctx_old_1", terminal="term_old_1",
                               event={"kind": "tool-start", "id": "call", "timeout": timeout})

    def test_live_model_drift_no_other_account_serves_is_listed_once_without_session_actions(self):
        self.tracking.rows[0]["card"]["status"]["name"] = "In Progress"
        self.open_lease(age=60)
        self.orcas["mac"].harness["ctx_old_1"] = shown(self.clock)
        self.check()
        self.report_model("gpt-luna")
        first = self.check()
        self.clock.now += 30
        second = self.check()
        [flag] = first["decisions"]
        self.assertEqual(second["decisions"], [flag])
        self.assertEqual((flag["kind"], flag["issue"], flag["role"]), ("model_drift", 1, "coder"))
        self.assertEqual((flag["lease_model"], flag["session_model"]), ("gpt-sol", "gpt-luna"))
        self.assertEqual(flag["at"], first["checked_at"])
        self.assertIn("not re-seated: no other codex account serves gpt-sol", flag["reason"])
        self.assertEqual({(action["kind"], action["state"].split(";")[0]) for action in first["actions"] + second["actions"]},
                         {("switch", "waiting: does not serve gpt-sol")})
        self.assertEqual((self.orcas["mac"].workers, self.sent("stop_worker"), self.sent("send_text")), ([], [], []))
        self.assertEqual(self.accounts.check_state("loop")["result"]["decisions"], [flag])

    def report_model(self, model):
        [lease] = self.leases()
        with open_project(self.project.database, clock=self.clock) as store:
            store.update_lease(lease.issue, lease.role, dispatch=lease.session.dispatch, terminal=lease.session.terminal,
                               event={"kind": "prompt", "model": model, "session_id": "lead-session"})

    def test_unknown_model_and_matching_manual_reroute_clear_drift(self):
        self.tracking.rows[0]["card"]["status"]["name"] = "In Progress"
        self.open_lease(age=60)
        self.orcas["mac"].harness["ctx_old_1"] = shown(self.clock)
        self.assertEqual(self.check()["decisions"], [])
        self.report_model("gpt-luna")
        [first] = self.check()["decisions"]
        self.report_model(None)
        self.assertEqual(self.check()["decisions"], [])
        self.clock.now += 20
        self.report_model("gpt-luna")
        [next_episode] = self.check()["decisions"]
        self.assertGreater(next_episode["at"], first["at"])

        [lease] = self.leases()
        with open_project(self.project.database, clock=self.clock) as store:
            store.replace_session(1, "coder", replace(lease.session, dispatch="ctx_new", route="codex/gpt-luna/medium"))
        self.orcas["mac"].harness["ctx_new"] = shown(self.clock)
        self.assertEqual(self.check()["decisions"], [])
        self.report_model("gpt-luna")
        self.assertEqual(self.check()["decisions"], [])
        self.report_model("gpt-sol")
        self.assertEqual(len(self.check()["decisions"]), 1)
        with open_project(self.project.database) as store:
            store.delete_lease(1, "coder")
        self.assertEqual(self.check()["decisions"], [])

    def test_a_live_worker_in_a_long_tool_call_keeps_its_lease_after_a_loop_reload(self):
        self.open_lease(age=40 * 60)
        self.start_tool(40 * 60, 60 * 60)
        self.orcas["mac"].harness["ctx_old_1"] = shown(self.clock, output_ago=40 * 60)
        self.loop = Loop([self.project], self.tracking, self.orcas, self.accounts, MACHINE, run="run_fleet",
                         clock=self.clock, jobs=self.jobs, log=self.logs.append, read_usage=self.read_usage, pull=quiet_pull)
        self.check()
        self.check()
        [lease] = self.leases()
        self.assertEqual((lease.session.dispatch, lease.restarts), ("ctx_old_1", 0))
        self.assertAlmostEqual(lease.updated_at, self.clock.now - 40 * 60, places=3)
        self.assertEqual(lease.harness["activity"], "working")
        self.assertEqual((self.orcas["mac"].workers, self.sent("stop_worker"), self.sent("send_text")), ([], [], []))

    def test_a_killed_worker_restarts_on_the_check_its_observation_requests(self):
        self.open_lease(age=60)
        self.orcas["mac"].harness["ctx_old_1"] = shown(self.clock, verdict="exited")
        self.check()
        self.assertEqual(self.orcas["mac"].workers, [])
        self.assertTrue(self.accounts.check_state("loop")["pending"])
        self.check()
        [lease] = self.leases()
        self.assertEqual(lease.restarts, 1)
        self.assertNotEqual(lease.session.dispatch, "ctx_old_1")
        self.assertIn({"dispatch": "ctx_old_1", "terminal": "term_old_1"}, self.sent("stop_worker"))

    def test_completed_call_without_post_hook_never_interrupts_a_live_worker(self):
        self.open_lease(age=1)
        transcript = self.project.database.with_name("lead.jsonl")
        payload = {"session_id": "lead", "transcript_path": str(transcript), "hook_event_name": "PreToolUse"}

        def hook(**fields):
            with open_project(self.project.database, clock=self.clock) as store:
                store.update_lease(1, "coder", dispatch="ctx_old_1", terminal="term_old_1",
                                   event=lifecycle_event(payload | fields))

        hook(tool_use_id="rejected")
        self.clock.now += 0.206
        transcript.write_text(json.dumps({
            "type": "user", "sessionId": "lead", "isSidechain": False,
            "message": {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "rejected", "is_error": True, "content": "denied"},
            ]},
        }) + "\n")
        hook(tool_use_id="later")
        hook(tool_use_id="later", hook_event_name="PostToolUse")
        for seconds in (365, 901):
            self.clock.now += seconds
            self.orcas["mac"].harness["ctx_old_1"] = shown(self.clock)
            self.check()
            self.assertEqual(self.sent("interrupt"), [])
            self.assertEqual(self.sent("stop_worker"), [])
            self.assertEqual(self.leases()[0].restarts, 0)

    def test_a_hung_tool_call_is_interrupted_and_prompted_not_restarted(self):
        self.open_lease(age=40 * 60)
        self.start_tool(40 * 60, 35 * 60)
        self.orcas["mac"].harness["ctx_old_1"] = shown(self.clock, output_ago=1)
        self.clock.now += 1
        self.check()
        self.assertEqual(self.sent("interrupt"), [{"dispatch": "ctx_old_1", "terminal": "term_old_1", "body": HUNG_PROMPT}])
        self.assertEqual(self.sent("send_text"), [])
        [lease] = self.leases()
        self.assertEqual((lease.session.dispatch, lease.restarts, lease.harness["turn"]["interrupted_at"]),
                         ("ctx_old_1", 0, self.clock.now))
        self.check()
        self.assertEqual(len(self.sent("interrupt")), 1)
        self.assertEqual(self.orcas["mac"].workers, [])

    def test_interrupt_checks_the_session_and_turn_before_sending(self):
        self.open_lease(age=120)
        self.start_tool(120, 60)
        [lease] = self.leases()
        orca = self.orcas["mac"]
        replaced = replace(lease, session=replace(lease.session, dispatch="ctx_other"))
        interrupt(orca, self.project, replaced, self.clock, MACHINE["accounts"])
        self.report_model("gpt-sol")
        interrupt(orca, self.project, lease, self.clock, MACHINE["accounts"])
        self.assertEqual(orca.calls, [])

    def test_refusal_starts_the_restart_window_without_retrying(self):
        self.open_lease(age=120)
        self.start_tool(120, 60)
        [lease] = self.leases()
        orca = self.orcas["mac"]
        orca.fail_next("interrupt")
        with self.assertRaises(OrcaError):
            interrupt(orca, self.project, lease, self.clock, MACHINE["accounts"])
        self.assertEqual(orca.calls, [("interrupt", {"dispatch": "ctx_old_1", "terminal": "term_old_1", "body": HUNG_PROMPT})])
        interrupt(orca, self.project, lease, self.clock, MACHINE["accounts"])
        self.assert_restart_window(1)

    def assert_restart_window(self, attempts):
        [lease] = self.leases()
        self.assertEqual(lease.harness["turn"]["interrupted_at"], self.clock.now)
        self.clock.now += 899
        self.check()
        self.assertEqual(len(self.sent("interrupt")), attempts)
        self.assertEqual(self.sent("send_text"), [])
        self.assertEqual(self.orcas["mac"].workers, [])
        [lease] = self.leases()
        self.assertIsNone(liveness_action(lease, self.clock.now, 600, 900))
        self.assertEqual(liveness_action(lease, self.clock.now + 1, 600, 900), "restart")

    def test_an_overlapping_tool_does_not_rearm_the_same_hung_turn(self):
        self.open_lease(age=120)
        self.start_tool(120, 60)
        self.check()
        with open_project(self.project.database, clock=self.clock) as store:
            store.update_lease(1, "coder", dispatch="ctx_old_1", terminal="term_old_1",
                               event={"kind": "tool-start", "id": "parallel", "timeout": 60})
        self.check()
        self.assertEqual(len(self.sent("interrupt")), 1)

    def test_goal_first_worker_reports_no_dispatch_and_waits_for_restart(self):
        session = LeaseSession("launch-example", "term_old_1", "mac", "acct-mac", ROUTE, "normal")
        with open_project(self.project.database, clock=lambda: self.clock.now - 120) as store:
            store.open_lease(1, "coder", repository=REPO, stage="Coding", session=session)
            store.update_lease(1, "coder", dispatch=session.dispatch, terminal=session.terminal,
                               event={"kind": "tool-start", "id": "call", "timeout": 60})
        self.check()
        self.assert_restart_window(0)
        actions = self.accounts.check_state("loop")["result"]["actions"]
        self.assertIn((1, "coder", "interrupt unavailable: no dispatch"),
                      [(a["issue"], a["role"], a["state"]) for a in actions if a["kind"] == "interrupt"])

    def test_an_unobservable_worker_falls_back_to_lease_age(self):
        self.open_lease(age=16 * 60)
        self.check()
        [lease] = self.leases()
        self.assertEqual(lease.restarts, 1)
        self.assertEqual(lease.harness, {"managed": True})


class ExitedLeaseRoundTest(RoundCase):
    def test_an_exited_coder_lease_on_a_handed_off_round_is_removed_and_ci_goes_on(self):
        self.push()
        with open_project(self.project.database, clock=self.clock) as store:
            store.open_lease(1, "coder", repository=REPO, stage="Coding",
                             session=LeaseSession("ctx_dup", "term_dup", "mac", "acct-mac", ROUTE, "normal"))
        events.confirm_exit(self.project.database, "ctx_dup", self.clock.now)
        self.runs(run(conclusion="success"))
        self.check()
        self.assertEqual((self.ticket().state, self.leases()), ("ci_pending", []))
        self.check()
        self.assertNotEqual(self.ticket().state, "ci_pending")
        self.assertEqual([lease for lease in self.leases() if lease.role == "coder"], [])
        self.assertEqual([call for call in self.starts() if "coder" in call.get("title", "")], [])


if __name__ == "__main__":
    unittest.main()
