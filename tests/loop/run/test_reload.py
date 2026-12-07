import os
from unittest.mock import patch

from fleet.cli import main
from fleet.loop.run import Loop

from .support import LoopCase, quiet_pull, row


class MachineReloadTest(LoopCase):
    def run_checks(self, checks, *args):
        with (
            patch.dict(os.environ, {"FLEET_CONFIG_DIR": str(self.dir), "ORCA_TERMINAL_HANDLE": "pane"}),
            patch("fleet.cli.loop.projects_at", return_value=[self.project]),
            patch("fleet.cli.loop.Orca", return_value=self.orcas["mac"]),
            patch("fleet.cli.loop.TrackingClient", return_value=self.tracking),
            patch("fleet.cli.loop.bind", return_value="run_fleet"),
            patch.object(Loop, "run", autospec=True, side_effect=checks),
        ):
            self.assertEqual(main(["loop", str(self.dir), *args]), 0)

    def write_config(self, loop_table):
        (self.dir / "config.toml").write_text('[accounts]\nlocal_host = "mac"\n' + loop_table, encoding="utf-8")

    def test_check_reloads_pause_keeps_last_good_config_and_recovers(self):
        self.tracking.rows = []
        self.write_config("[loop]\npaused = false\n")

        def checks(loop, _stop):
            with (
                patch.object(loop, "read_usage", self.read_usage),
                patch.object(loop, "pull", quiet_pull),
                patch.object(loop, "clock", self.clock),
                patch.object(loop, "jobs", self.jobs),
            ):
                self.assertFalse(loop.check()["paused"])
                self.jobs.wait(5)
                self.open_lease(issue=2, age=11 * 60)
                self.open_lease(issue=3, age=16 * 60)
                self.tracking.rows = [row(1), row(2, status="In Progress"), row(3, status="In Progress")]

                self.write_config("[loop]\npaused = true\n")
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

        self.run_checks(checks)
