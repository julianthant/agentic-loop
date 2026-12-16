import json

from fleet.config.machine import load_machine
from fleet.loop.run.custody import reconcile
from tests.cli.controls_support import MACHINE, OPUS, SOL, ControlsCase


class StandaloneSeatsTest(ControlsCase):
    def test_live_roles_count_against_their_account_until_confirmed_exit(self):
        (self.config / "config.toml").write_text(
            MACHINE + "\nacct-claude = { sessions = 1 }\n", encoding="utf-8")
        configured = load_machine()["accounts"]
        orcas = {"mac": self.orca}
        for command in (("plan", "start", "--issue", "12"), ("audit", "start"), ("ticket-check", "start")):
            with self.subTest(command=command[0]):
                code, output, error = self.fleet(*command)
                self.assertEqual((code, error), (0, ""))
                role = json.loads(output)
                self.assertEqual(role["account"], "acct-claude")
                self.orca.harness[role["dispatch"]] = {
                    "worker": {"state": "ready", "agentTerminalHandle": role["terminal"]}}
                self.assertEqual(reconcile(orcas, self.accounts, configured), [])

                code, output, error = self.fleet("start", "7", "--route", OPUS)
                self.assertEqual((code, output), (75, ""), error)
                self.assertIn("no free sessions", error)
                self.assertEqual(self.tracking.cards, [])
                self.assertEqual(self.leases(), [])

                self.orca.harness[role["dispatch"]] = {
                    "worker": {"state": "stopped", "agentTerminalHandle": role["terminal"]}}
                self.assertEqual(reconcile(orcas, self.accounts, configured), [role["dispatch"]])

        code, output, error = self.fleet("start", "7", "--route", OPUS)
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(json.loads(output)["account"], "acct-claude")

    def test_coder_uses_a_free_route_when_the_first_account_has_a_planner(self):
        (self.config / "config.toml").write_text(
            MACHINE.replace("claude/fable/medium", SOL), encoding="utf-8")
        self.assertEqual(self.fleet("plan", "start", "--issue", "12")[0], 0)

        code, output, error = self.fleet("start", "7")

        self.assertEqual((code, error), (0, ""))
        self.assertEqual(json.loads(output)["account"], "acct-claude")

    def test_retry_reuses_the_only_seat_without_charging_it_twice(self):
        config = self.config / "config.toml"
        config.write_text(MACHINE + "\nacct-claude = { sessions = 1 }\n", encoding="utf-8")
        command = ("plan", "start", "--issue", "12")
        first = self.fleet(*command)
        self.assertEqual(first[0], 0, first[2])

        self.assertEqual(self.fleet(*command), first)
        self.assertEqual(len(self.orca.workers), 1)

        config.write_text(MACHINE + "\nacct-claude = { sessions = 2 }\n", encoding="utf-8")
        self.assertEqual(self.fleet("start", "7", "--route", OPUS)[0], 0)
        self.assertEqual(self.fleet("start", "8", "--route", OPUS)[0], 75)
