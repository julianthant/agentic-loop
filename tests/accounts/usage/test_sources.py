from unittest import TestCase

from fleet.accounts.usage.sources import OrcaUsage
from fleet.store.accounts import UsageReading, UsageWindow
from tests.orca.test_adapter import PairedRunner, ok


class OrcaUsageTest(TestCase):
    def test_reads_active_inactive_and_host_level_usage_without_switching(self):
        data = {
            "codex": {"activeAccountId": "active"},
            "antigravity": {"activeAccountId": None},
            "rateLimits": {
                "codex": {
                    "status": "ok", "updatedAt": 13000,
                    "session": {"usedPercent": 5, "resetsAt": 49000},
                },
                "inactiveCodexAccounts": [
                    {"accountId": "inactive", "rateLimits": {
                        "status": "ok", "updatedAt": 15000,
                        "weekly": {"usedPercent": 100, "resetsAt": 99000},
                    }},
                    {"accountId": "unreadable", "rateLimits": {
                        "status": "error", "updatedAt": 15000,
                        "weekly": {"usedPercent": 0, "resetsAt": 99000},
                    }},
                ],
                "antigravity": {
                    "status": "ok", "updatedAt": 11000,
                    "session": {"usedPercent": 50, "resetsAt": None},
                },
            },
        }

        runner = PairedRunner(ok(data), ok(data))
        machine = {"accounts": {"local_host": "this-machine"},
                   "hosts": {"build-host": {"environment": "Paired Build"}}}
        read_host = OrcaUsage(machine, runner=runner)
        expected = {
            ("codex", "active"): UsageReading(13, (UsageWindow("session", 5, 49),)),
            ("codex", "inactive"): UsageReading(15, (UsageWindow("weekly", 100, 99),)),
            ("antigravity", "system"): UsageReading(11, (UsageWindow("session", 50, None),)),
        }
        self.assertEqual(expected, read_host("this-machine"))
        self.assertEqual(expected, read_host("build-host"))
        self.assertEqual(runner.commands, [["orca", "account", "list", "--json"]])
        self.assertEqual(runner.calls[0], ["orca", "account", "list", "--json"])
        for argv in runner.calls[1:]:
            self.assertEqual(argv[-3:], ["--environment", "Paired Build", "--json"])
