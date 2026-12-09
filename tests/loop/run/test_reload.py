import os
from unittest.mock import patch

from fleet.cli import main
from fleet.config.machine import DEFAULT_SESSIONS
from fleet.loop.run import Loop

from .support import LoopCase, quiet_pull, row


class MachineReloadTest(LoopCase):
    def run_checks(self, checks, *args):
        def run(loop, _stop):
            with (
                patch.object(loop, "pull", quiet_pull),
                patch.object(loop, "clock", self.clock),
                patch.object(loop, "jobs", self.jobs),
            ):
                checks(loop)

        with (
            patch.dict(os.environ, {"FLEET_CONFIG_DIR": str(self.dir), "ORCA_TERMINAL_HANDLE": "pane"}),
            patch("fleet.cli.loop.projects_at", return_value=[self.project]),
            patch("fleet.cli.loop.Orca", return_value=self.orcas["mac"]),
            patch("fleet.cli.loop.TrackingClient", return_value=self.tracking),
            patch("fleet.cli.loop.bind", return_value="run_fleet"),
            patch("fleet.loop.run.actions.time", self.clock),
            patch.object(Loop, "run", autospec=True, side_effect=run),
        ):
            self.assertEqual(main(["loop", str(self.dir), *args]), 0)

    def write_config(self, loop_table, extra=""):
        (self.dir / "config.toml").write_text(
            'orca_route = ["codex"]\n'
            '[accounts]\nlocal_host = "mac"\n[accounts.acct-mac]\nagent = "codex"\nhosts = ["mac"]\n'
            '[tiers]\nnormal = ["codex/gpt-sol/medium"]\n' + loop_table + extra,
            encoding="utf-8",
        )

    def test_check_reloads_pause_keeps_last_good_config_and_recovers(self):
        self.tracking.rows = []
        self.write_config("[loop]\npaused = false\n")

        def checks(loop):
            self.assertFalse(loop.check()["paused"])
            self.jobs.wait(5)
            self.open_lease(issue=2, age=11 * 60)
            self.open_lease(issue=3, age=16 * 60)
            self.tracking.rows = [row(1), row(2, status="In Progress"), row(3, status="In Progress")]

            self.write_config("[loop]\npaused = true\n", "[limits.acct-mac]\nsessions = 3\n")
            self.clock.now += 60
            paused = loop.check()
            self.jobs.wait(5)
            self.assertTrue(paused["paused"])
            self.assertEqual(paused["actions"], [])
            self.assertEqual(self.orcas["mac"].workers, [])
            self.assertFalse(any(name == "send_text" for name, _ in self.orcas["mac"].calls))
            self.assertEqual(self.accounts.check_state("loop")["result"], paused)

            self.write_config("[loop]\npaused = [")
            self.clock.now += 60
            broken = loop.check()
            self.jobs.wait(5)
            self.assertTrue(broken["paused"])
            self.assertEqual(broken["actions"], [])
            self.assertTrue(broken["config_error"])
            self.assertEqual(self.accounts.check_state("loop")["result"], broken)

            self.write_config("[loop]\npaused = false\n")
            self.clock.now += 60
            resumed = loop.check()
            self.jobs.wait(5)
            self.assertFalse(resumed["paused"])
            self.assertNotIn("config_error", resumed)
            self.assertEqual({action["kind"] for action in resumed["actions"]}, {"start", "restart", "prompt"})

            self.write_config("[loop]\npaused = [")
            self.tracking.rows.append(row(4, body="Branch: task/b"))
            self.clock.now += 60
            still_running = loop.check()
            self.jobs.wait(5)
            self.assertFalse(still_running["paused"])
            self.assertTrue(still_running["config_error"])
            self.assertIn((4, "status", "In Progress"), self.tracking.cards)

        with patch("fleet.loop.run.check_accounts") as read_usage:
            self.run_checks(checks)
        self.assertEqual([call.args[1]["limits"] for call in read_usage.call_args_list],
                         [{"acct-mac": {"sessions": DEFAULT_SESSIONS}}, {"acct-mac": {"sessions": 3}},
                          {"acct-mac": {"sessions": 3}}, {"acct-mac": {"sessions": DEFAULT_SESSIONS}},
                          {"acct-mac": {"sessions": DEFAULT_SESSIONS}}])

    def test_cli_pause_remains_active_after_config_unpauses(self):
        self.write_config("[loop]\npaused = true\n")

        def checks(loop):
            first = loop.check()
            self.assertTrue(first["paused"])
            self.write_config("[loop]\npaused = false\n")
            self.clock.now += 60
            second = loop.check()
            self.assertTrue(second["paused"])
            self.assertEqual(second["actions"], [])

        self.run_checks(checks, "--paused")
