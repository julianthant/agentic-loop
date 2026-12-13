import unittest

from fleet.orca.adapter import Orca, OrcaError
from fleet.orca.harness import read_harness
from tests.orca.support import Runner, ok

NOW = 1_796_600_000.0


def shown(verdict="live", activity="working", terminal_state="active", output_ms=1_796_599_970_000,
          progress="2026-12-06 23:30:00", wait=None):
    return {
        "dispatch": {"id": "ctx_1", "progressUpdatedAt": progress, "lastHeartbeatAt": None},
        "projection": {"liveness": {"verdict": verdict}, "stage": {"activity": activity},
                       "resource": {"terminalState": terminal_state}},
        "terminal": {"connected": True, "lastOutputAt": output_ms, "agentWait": wait},
        "observation": {"status": verdict, "agentWait": wait},
    }


class ReadHarnessTest(unittest.TestCase):
    def test_reads_the_full_worker_show_record(self):
        self.assertEqual(read_harness(shown(), NOW), {
            "liveness": "live", "activity": "working", "terminal_state": "active", "connected": True,
            "output_at": 1_796_599_970.0, "progress_at": 1_796_599_800.0, "waiting": False, "observed_at": NOW,
        })

    def test_missing_fields_read_as_unknown(self):
        self.assertEqual(read_harness({}, NOW), {
            "liveness": None, "activity": None, "terminal_state": None, "connected": None,
            "output_at": None, "progress_at": None, "waiting": False, "observed_at": NOW,
        })

    def test_progress_times_in_iso_or_milliseconds(self):
        for value, expected in (("2026-12-06T23:30:00.000Z", 1_796_599_800.0), (1_796_599_800_000, 1_796_599_800.0),
                                ("not a time", None), (None, None)):
            with self.subTest(value=value):
                self.assertEqual(read_harness(shown(progress=value), NOW)["progress_at"], expected)

    def test_a_worker_parked_on_a_human_prompt_is_waiting(self):
        self.assertTrue(read_harness(shown(wait={"evidence": "hook"}), NOW)["waiting"])


class AdapterTest(unittest.TestCase):
    def test_worker_state_reads_the_full_record_within_a_short_timeout(self):
        timeouts = []
        runner = Runner(ok({"projection": {"liveness": {"verdict": "live"}}}))
        state = Orca(lambda argv, timeout: (timeouts.append(timeout), runner(argv, timeout))[1]).worker_state("ctx_1")
        self.assertEqual(state, {"projection": {"liveness": {"verdict": "live"}}})
        self.assertEqual(runner.calls, [
            ["orca", "orchestration", "worker-show", "--dispatch", "ctx_1", "--full", "--json"],
        ])
        self.assertEqual(timeouts, [20])

    def test_interrupt_sends_only_the_rerun_message(self):
        for status in ("stop requested", "stopped current turn"):
            with self.subTest(status=status):
                runner = Runner(ok({"messageId": "m1", "interrupt": status}))
                Orca(runner).interrupt("ctx_1", "term_1", "Rerun the tool")
                self.assertEqual(runner.calls, [[
                    "orca", "orchestration", "send", "--to", "dispatch:ctx_1", "--interrupt", "--type", "handoff",
                    "--subject", "Tool deadline exceeded", "--body", "Rerun the tool", "--json",
                ]])

    def test_interrupt_targets_a_paired_workers_dispatch_on_the_run_host(self):
        runner = Runner(ok({"messageId": "m1", "interrupt": "stop requested"}))
        Orca(runner, environment="Paired").interrupt("ctx_1", "term_1", "Rerun the tool")
        self.assertEqual(runner.calls[0][-3:], ["--environment", "local", "--json"])

    def test_interrupt_refusal_or_missing_acceptance_names_the_terminal_without_fallback(self):
        for reply in ((1, '{"ok":false,"error":{"message":"refused"}}'), ok({}), ok({"messageId": "m1"}),
                      ok({"interrupt": "stop requested"}),
                      ok({"messageId": "m1", "interrupt": "not available for this agent (delivered as normal mail)"})):
            with self.subTest(reply=reply):
                runner = Runner(reply)
                with self.assertRaisesRegex(OrcaError, "term_1"):
                    Orca(runner).interrupt("ctx_1", "term_1", "Rerun the tool")
                self.assertEqual(len(runner.calls), 1)
                self.assertEqual(runner.calls[0][1:3], ["orchestration", "send"])

    def test_remote_worker_state_reads_the_dispatch_on_the_run_host(self):
        runner = Runner(ok(shown()))
        self.assertEqual(read_harness(Orca(runner, environment="Paired").worker_state("ctx_1"), NOW)["liveness"], "live")
        self.assertEqual(runner.calls[0][-3:], ["--environment", "local", "--json"])

    def test_a_goal_first_worker_uses_its_actual_terminal_connection(self):
        runner = Runner(ok({"terminal": {"connected": False}}))
        state = Orca(runner).worker_state("launch-example", terminal="pane-one")
        self.assertEqual(read_harness(state, NOW)["liveness"], "exited")
        self.assertEqual(runner.calls, [["orca", "terminal", "show", "--terminal", "pane-one", "--json"]])


if __name__ == "__main__":
    unittest.main()
