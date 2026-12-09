import unittest
from time import time

from fleet.loop.run.actions import Seat, claim_text
from fleet.orca.adapter import retry_id
from tests.cli import test_controls as controls

REPO, SOL, OPUS = controls.REPO, controls.SOL, controls.OPUS


class StartClaimTest(unittest.TestCase):
    setUp = controls.ControlsTest.setUp
    orca_at = controls.ControlsTest.orca_at
    read_usage = controls.ControlsTest.read_usage
    fleet = controls.ControlsTest.fleet
    leases = controls.ControlsTest.leases
    starts = controls.ControlsTest.starts
    add_remote_host = controls.ControlsTest.add_remote_host

    def test_a_claim_off_the_loop_host_is_refused_until_reserved_and_then_only_replayed(self):
        self.add_remote_host()
        config = self.config / "config.toml"
        config.write_text(config.read_text(encoding="utf-8").replace(
            'orca_route = ["codex", "claude"]', 'orca_route = ["claude"]'), encoding="utf-8")
        self.tracking.rows[0]["card"]["agent"] = {"text": claim_text(Seat("pc", "acct-pc", SOL, "normal", "0123456789ab"))}
        reserved = {"run": "run_fleet", "host": "pc", "account": "acct-pc", "route": SOL, "tier": "normal",
                    "orca_account": "acct-pc", "checked_at": time()}
        for argv, refusal in ((("start", "7"), "off the loop host"), (("start", "7", "--host", "mac"), "off the loop host"),
                              (("start", "7", "--host", "mac"), "replay it"), (("start", "7", "--route", OPUS), "replay it")):
            if refusal == "replay it":  # Orca may have started the reserved worker; a new claim would start a second
                self.accounts.record_check(f"worker_start:{retry_id(f'fleet:{REPO}#7:coder:claim-0123456789ab')}", reserved)
            code, _, err = self.fleet(*argv)
            self.assertEqual((code, refusal in err), (1, True))
        self.assertEqual((self.starts(), self.orcas.get("Paired PC") and self.orcas["Paired PC"].workers), ([], None))
        configured = config.read_text(encoding="utf-8")
        config.write_text(configured.replace("[limits]", "[limits]\nacct-pc = { sessions = 0 }"), encoding="utf-8")
        code, _, err = self.fleet("start", "7", "--host", "mac")
        self.assertEqual(code, 1)
        self.assertIn("Restore its seat configuration to replay it", err)
        self.assertEqual(self.starts(), [])
        config.write_text(configured, encoding="utf-8")
        self.assertEqual(self.fleet("start", "7")[0], 0)
        self.assertEqual((len(self.orcas["Paired PC"].workers), [lease.session.host for lease in self.leases()]), (1, ["pc"]))
