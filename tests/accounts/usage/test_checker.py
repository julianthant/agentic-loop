from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from fleet.accounts.usage import UNREACHABLE_READ, check_accounts, hold_for_quota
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
        self.assertEqual("unreachable", local.reason)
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

    def test_hold_ends_when_a_later_reading_shows_the_window_reset(self):
        def read(used, observed=30, reset=500):
            return lambda host: {("codex", "example"): UsageReading(observed, (UsageWindow("session", used, reset),))}

        check_accounts(self.store, self.config, read_host=read(10), now=20)
        hold_for_quota(self.store, self.key, resets_at=3600, now=25)
        check_accounts(self.store, self.config, read_host=read(100), now=31)
        self.assertEqual("quota hold", self.store.list_accounts(now=32)[0].reason)
        check_accounts(self.store, self.config, read_host=read(5, 40, 900), now=41)
        row, = self.store.list_accounts(now=42)
        self.assertTrue(row.available)
        self.assertIsNone(row.quota_until)

    def test_an_old_reading_names_its_age_and_is_never_free(self):
        def read(host):
            return {("codex", "example"): UsageReading(10, (UsageWindow("session", 1, None),))}

        check_accounts(self.store, self.config, read_host=read, now=20)
        row, = self.store.list_accounts(now=10 + 20 * 60)
        self.assertFalse(row.available)
        self.assertEqual("usage stale: 20m", row.reason)

    def test_slow_pass_cannot_restore_an_account_removed_by_a_newer_pass(self):
        def read(host):
            check_accounts(self.store, {"accounts": {}}, read_host=lambda host: {}, now=21)
            window = UsageWindow("session", 10, 60)
            return {("codex", "example"): UsageReading(10, (window,))}

        check_accounts(self.store, self.config, read_host=read, now=20)
        self.assertEqual([], self.store.list_accounts())
        self.assertEqual(21, self.store.last_checked_at())

    def test_checker_prunes_removed_accounts_even_when_the_host_is_unreadable(self):
        check_accounts(self.store, self.config,
                       read_host=lambda host: {("codex", "example"): UsageReading(20, ())}, now=20)
        other = AccountKey("local", "codex", "other")

        def unreadable(host):
            raise TimeoutError("unreachable")

        config = {"accounts": {"other": {"agent": "codex", "hosts": ["local"]}}}
        check_accounts(self.store, config, read_host=unreadable, now=21)
        self.assertEqual([other], [row.key for row in self.store.list_accounts(now=21)])

    def test_slow_pass_cannot_remove_an_account_added_by_a_newer_pass(self):
        reading = UsageReading(21, ())
        check_accounts(self.store, self.config, read_host=lambda host: {("codex", "example"): reading}, now=21)
        check_accounts(self.store, {"accounts": {}}, now=20)
        self.assertEqual([self.key], [row.key for row in self.store.list_accounts(now=21)])

    def test_launch_sign_in_hold_requires_a_reading_after_the_cooldown(self):
        def read(at):
            check_accounts(self.store, self.config,
                           read_host=lambda host: {("codex", "example"): UsageReading(at, ())}, now=at)

        read(20)
        self.store.record_sign_in_hold(self.key, now=21, until=50)
        self.store.record_sign_in_hold(self.key, now=30)
        read(49)
        self.assertEqual("sign-in required", self.store.list_accounts(now=49)[0].reason)
        read(51)
        self.assertTrue(self.store.list_accounts(now=51)[0].available)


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

    def test_an_account_whose_orca_read_failed_on_the_network_is_unreachable_until_it_reads_again(self):
        self.up = True
        self.check(100)
        self.read = lambda host: {("codex", "example"): UNREACHABLE_READ}
        row = self.check(200)
        self.assertEqual("unreachable", row.reason)
        self.assertIsNone(row.quota_until)
        self.read = lambda host: {("codex", "example"): UsageReading(201, (UsageWindow("session", 10, None),))}
        self.assertTrue(self.check(201).available)
