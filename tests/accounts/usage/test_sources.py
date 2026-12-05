import json
from unittest import TestCase

from fleet.accounts.usage.sources import OrcaUsage
from fleet.store.accounts import UsageReading, UsageWindow


class OrcaUsageTest(TestCase):
    def test_reads_active_inactive_and_host_level_usage_without_switching(self):
        calls = []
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

        def run(argv, timeout):
            calls.append(argv)
            return 0, json.dumps({"ok": True, "result": data})

        read_host = OrcaUsage(local_host="this-machine", runner=run)
        expected = {
            ("codex", "active"): UsageReading(13, (UsageWindow("session", 5, 49),)),
            ("codex", "inactive"): UsageReading(15, (UsageWindow("weekly", 100, 99),)),
            ("antigravity", "system"): UsageReading(11, (UsageWindow("session", 50, None),)),
        }
        self.assertEqual(expected, read_host("this-machine"))
        self.assertEqual(expected, read_host("build-host"))
        self.assertEqual([
            ["orca", "account", "list", "--json"],
            ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
             "--", "build-host", "orca account list --json"],
        ], calls)
