from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from fleet.accounts.usage import check_accounts, check_if_due, hold_for_quota
from fleet.store.accounts import AccountKey, AccountsStore, UsageReading, UsageWindow


class CheckerTest(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = AccountsStore(Path(directory.name) / "accounts.sqlite3")
        self.config = {"accounts": {"example": {"agent": "codex", "hosts": ["local"]}}}
        self.key = AccountKey("local", "codex", "example")

    def test_exhausted_account_recovers_at_reset(self):
        def read(host):
            self.assertEqual("local", host)
            return {("codex", "example"): UsageReading(10, (UsageWindow("session", 100, 60),))}

        check_accounts(self.store, self.config, read_host=read, now=20)
        row, = self.store.list_accounts(now=59)
        self.assertEqual(self.key, row.key)
        self.assertFalse(row.available)
        self.assertEqual("quota exhausted", row.reason)
        self.assertEqual((UsageWindow("session", 100, 60),), row.windows)
        row, = self.store.list_accounts(now=60)
        self.assertTrue(row.available)
        self.assertIsNone(row.reason)

    def test_unreadable_host_preserves_last_reading_and_checks_other_hosts(self):
        self.config["accounts"]["example"]["hosts"].append("build-host")
        reading = UsageReading(10, (UsageWindow("weekly", 32, 80),))
        check_accounts(
            self.store, self.config, read_host=lambda host: {("codex", "example"): reading}, now=20
        )

        def read(host):
            if host == "local":
                raise TimeoutError("unreachable")
            return {("codex", "example"): UsageReading(25, (UsageWindow("weekly", 54, 80),))}

        check_accounts(self.store, self.config, read_host=read, now=30)
        remote, local = self.store.list_accounts(now=30)
        self.assertFalse(local.available)
        self.assertEqual("usage source unavailable", local.reason)
        self.assertTrue(local.stale)
        self.assertEqual(reading.windows, local.windows)
        self.assertEqual(10, local.observed_at)
        self.assertEqual(30, local.checked_at)
        self.assertTrue(remote.available)
        self.assertEqual(54, remote.windows[0].used_percent)

    def test_quota_hold_survives_a_new_reading_and_expires(self):
        reading = UsageReading(10, (UsageWindow("session", 10, 60),))
        def read(host):
            return {("codex", "example"): reading}
        check_accounts(self.store, self.config, read_host=read, now=20)
        self.assertTrue(hold_for_quota(self.store, self.key, resets_at=60, now=21))
        self.assertTrue(hold_for_quota(self.store, self.key, resets_at=50, now=22))
        check_accounts(self.store, self.config, read_host=read, now=30)
        row, = self.store.list_accounts(now=59)
        self.assertEqual("quota hold", row.reason)
        self.assertTrue(self.store.list_accounts(now=60)[0].available)
        self.assertFalse(hold_for_quota(self.store, self.key, resets_at=60, now=60))

    def test_check_if_due_runs_initial_periodic_and_forced_passes(self):
        def read(host):
            calls.append(host)
            return {}

        calls = []
        self.assertTrue(check_if_due(self.store, self.config, read_host=read, now=10))
        self.assertFalse(check_if_due(self.store, self.config, read_host=read, now=309))
        self.assertTrue(check_if_due(self.store, self.config, read_host=read, now=310))
        self.assertTrue(check_if_due(self.store, self.config, read_host=read, now=311, force=True))
        self.assertFalse(check_if_due(self.store, self.config, read_host=read, now=312))
        self.assertEqual(["local", "local", "local"], calls)

    def test_slow_pass_cannot_restore_an_account_removed_by_a_newer_pass(self):
        def read(host):
            check_accounts(self.store, {"accounts": {}}, read_host=lambda host: {}, now=21)
            window = UsageWindow("session", 10, 60)
            return {("codex", "example"): UsageReading(10, (window,))}

        check_accounts(self.store, self.config, read_host=read, now=20)
        self.assertEqual([], self.store.list_accounts())
        self.assertEqual(21, self.store.last_checked_at())
