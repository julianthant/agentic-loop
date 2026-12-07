from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from fleet.accounts.usage import check_accounts
from fleet.accounts.usage.sources import OrcaUsage
from fleet.store.accounts import AccountKey, AccountsStore, Unreachable, UsageReading, UsageWindow
from tests.orca.support import ok


class UnreachableHostTest(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = AccountsStore(Path(directory.name) / "accounts.sqlite3")
        self.config = {"accounts": {"example": {"agent": "codex", "hosts": ["local"]}}}
        self.calls = []
        self.up = False

    def read(self, host):
        self.calls.append(host)
        if not self.up:
            raise TimeoutError("chatgpt.com unreachable")
        return {("codex", "example"): UsageReading(self.now, (UsageWindow("session", 10, None),))}

    def check(self, now):
        self.now = now
        check_accounts(self.store, self.config, read_host=self.read, now=now)
        row, = self.store.list_accounts(now=now)
        return row

    def test_an_unreachable_host_backs_off_and_its_accounts_stay_unavailable_but_not_exhausted(self):
        row = self.check(100)
        self.assertEqual(1, len(self.calls))
        self.assertEqual("unreachable", row.reason)
        self.assertIsNone(row.quota_until)
        self.check(159)
        self.assertEqual(1, len(self.calls))
        self.check(160)
        self.assertEqual(2, len(self.calls))
        self.assertEqual("unreachable", self.check(279).reason)
        self.assertEqual(2, len(self.calls))
        self.up = True
        row = self.check(280)
        self.assertEqual(3, len(self.calls))
        self.assertTrue(row.available)
        self.check(281)
        self.assertEqual(4, len(self.calls))

    def test_only_a_newer_good_reading_lifts_an_unreachable_observation(self):
        def good(at):
            return {("codex", "example"): UsageReading(at, (UsageWindow("session", 10, None),))}

        self.read = lambda host: good(100)
        self.assertTrue(self.check(100).available)
        self.read = lambda host: {("codex", "example"): Unreachable(200)}
        row = self.check(200)
        self.assertEqual("unreachable", row.reason)
        self.assertIsNone(row.quota_until)
        self.read = lambda host: good(150)
        self.assertEqual("unreachable", self.check(260).reason)
        self.assertEqual("unreachable", self.check(400).reason)
        self.read = lambda host: good(401)
        self.assertTrue(self.check(401).available)

    def test_a_pass_that_finishes_after_a_newer_one_changes_nothing(self):
        self.read = lambda host: {("codex", "example"): UsageReading(300, (UsageWindow("session", 10, None),))}
        self.assertTrue(self.check(300).available)
        self.store.record_pass({AccountKey("local", "codex", "example"): Unreachable(250)}, now=250)
        row, = self.store.list_accounts(now=300)
        self.assertTrue(row.available)


class OrcaOutageTest(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = AccountsStore(Path(directory.name) / "accounts.sqlite3")
        self.machine = {"accounts": {"local_host": "mac",
                                     "down-1": {"agent": "codex", "hosts": ["mac"]},
                                     "down-2": {"agent": "codex", "hosts": ["mac"]},
                                     "fine": {"agent": "codex", "hosts": ["pc"]}}}
        self.rows = {}

    def orca(self, host, names, row):
        self.rows[host] = {"rateLimits": {"inactiveCodexAccounts": [
            {"accountId": name, "rateLimits": row} for name in names]}}

    def read(self, host):
        return OrcaUsage(self.machine, runner=lambda argv, timeout: ok(self.rows[host]))("mac")

    def check(self, now, *, down_ok=False):
        stamp = now * 1000
        if down_ok:
            self.orca("mac", ("down-1", "down-2"), {"status": "ok", "updatedAt": stamp,
                                                    "session": {"usedPercent": 5, "resetsAt": None}})
        else:
            self.orca("mac", ("down-1", "down-2"), {"status": "error", "updatedAt": stamp,
                                                    "error": "account/read failed: workspace routing discovery timed out"})
        self.orca("pc", ("fine",), {"status": "ok", "updatedAt": stamp, "session": {"usedPercent": 5, "resetsAt": None}})
        check_accounts(self.store, self.machine, read_host=self.read, now=now)
        rows = {row.key.account: row for row in self.store.list_accounts(now=now)}
        self.assertTrue(rows["fine"].available, rows["fine"].reason)
        self.assertIsNone(self.store.check_state("usage_unreachable:pc:codex")["result"])
        return rows, self.store.check_state("usage_unreachable:mac:codex")["result"]

    def test_a_provider_outage_on_a_host_backs_off_1_2_4_8_then_15_minutes_and_recovers(self):
        now, waits = 1000, []
        for _ in range(6):
            rows, held = self.check(now)
            self.assertEqual({rows[name].reason for name in ("down-1", "down-2")}, {"unreachable"})
            waits.append(held["until"] - now)
            rows, _ = self.check(held["until"] - 1, down_ok=True)
            self.assertEqual(rows["down-1"].reason, "unreachable")
            now = held["until"]
        self.assertEqual(waits, [60, 120, 240, 480, 900, 900])
        rows, held = self.check(now, down_ok=True)
        self.assertTrue(rows["down-1"].available, rows["down-1"].reason)
        self.assertEqual(held["failures"], 0)
