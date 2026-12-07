from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from fleet.accounts.usage import check_accounts
from fleet.accounts.usage.sources import OrcaUsage
from fleet.store.accounts import AccountKey, AccountsStore, UsageReading, UsageWindow
from tests.orca.support import PairedRunner, ok

KEY = AccountKey("local", "codex", "example")


class Clock:
    def __init__(self, *times):
        self.times = list(times)

    def __call__(self):
        return self.times.pop(0) if len(self.times) > 1 else self.times[0]


class ProbeEvidenceTest(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = AccountsStore(Path(directory.name) / "accounts.sqlite3")
        self.machine = {"accounts": {"example": {"agent": "codex", "hosts": ["local"]}}}
        self.reads = []

    def check(self, *times, read):
        def host(name):
            self.reads.append(name)
            return read()

        with patch("fleet.accounts.usage.time", Clock(*times)):
            check_accounts(self.store, self.machine, read_host=host)
        return self.store.check_state("usage_unreachable:local")["result"]

    def row(self, now):
        row, = self.store.list_accounts(now=now)
        return row

    def test_a_host_timeout_late_in_a_pass_holds_from_the_probe_time(self):
        self.store.record_pass({KEY: UsageReading(110, (UsageWindow("session", 5, None),))}, now=95)

        def timeout():
            raise TimeoutError("timed out")

        held = self.check(100, 130, read=timeout)
        self.assertEqual(self.row(140).reason, "unreachable")
        self.assertEqual(getattr(self.row(140), "unreachable_kind", None), "timeout")
        self.assertEqual(held["until"], 190)
        held = self.check(150, read=timeout)
        self.assertEqual(self.reads, ["local"])
        self.assertEqual(held["until"], 190)
        self.assertEqual(self.row(160).reason, "unreachable")

    def test_a_cached_older_good_reading_keeps_the_newer_windows_and_eligibility(self):
        self.store.record_pass({KEY: UsageReading(150, (UsageWindow("session", 5, None),))}, now=150)
        self.store.record_pass({KEY: UsageReading(140, (UsageWindow("session", 60, None),))}, now=160)
        row = self.row(170)
        self.assertTrue(row.available, row.reason)
        self.assertEqual(row.windows, (UsageWindow("session", 5, None),))

    def test_an_older_usage_error_leaves_a_newer_good_reading_usable(self):
        self.store.record_pass({KEY: UsageReading(150, (UsageWindow("session", 5, None),))}, now=150)
        data = {"rateLimits": {"inactiveCodexAccounts": [{"accountId": "example", "rateLimits": {
            "status": "error", "updatedAt": 140_000, "error": "rate limit endpoint said no"}}]}}
        self.check(160, read=lambda: OrcaUsage(self.machine, runner=PairedRunner(ok(data)))("local"))
        row = self.row(170)
        self.assertTrue(row.available, row.reason)


class StructuredNetworkKindTest(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = AccountsStore(Path(directory.name) / "accounts.sqlite3")
        self.machine = {"accounts": {"local_host": "mac", "down-1": {"agent": "codex", "hosts": ["mac"]},
                                     "down-2": {"agent": "codex", "hosts": ["mac"]}}}
        self.reads = []

    def read(self, host):
        self.reads.append(self.now)
        rows = [{"accountId": name, "rateLimits": {"status": "error", "updatedAt": self.now * 1000,
                                                   "usageMetadata": {"failureKind": "network"}}}
                for name in ("down-1", "down-2")]
        return OrcaUsage(self.machine, runner=lambda argv, timeout: ok(
            {"rateLimits": {"inactiveCodexAccounts": rows}}))("mac")

    def check(self, now):
        self.now = now
        check_accounts(self.store, self.machine, read_host=self.read, now=now)
        return {row.key.account: row for row in self.store.list_accounts(now=now)}

    def test_a_network_failure_kind_without_error_text_holds_the_provider_and_skips_the_next_probe(self):
        rows = self.check(1000)
        self.assertEqual({row.reason for row in rows.values()}, {"unreachable"})
        held = self.store.check_state("usage_unreachable:mac:codex")["result"]
        self.assertEqual(held["until"], 1060)
        self.check(1030)
        self.assertEqual(self.reads, [1000])
        self.check(1060)
        self.assertEqual(self.reads, [1000, 1060])
