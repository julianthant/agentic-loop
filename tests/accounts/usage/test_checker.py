from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from fleet.accounts.usage import check_accounts, hold_for_quota
from fleet.accounts.usage.sources import OrcaUsage
from fleet.store.accounts import AccountKey, AccountsStore, UsageReading, UsageWindow
from tests.orca.support import PairedRunner, ok

NOW = 50000
CLAUDE = {"accounts": {
    "local_host": "local",
    "claude-active": {"agent": "claude", "hosts": ["local"], "orca_id": "active"},
    "claude-idle": {"agent": "claude", "hosts": ["local"], "orca_id": "idle"},
}}
ACTIVE = AccountKey("local", "claude", "claude-active")
IDLE = AccountKey("local", "claude", "claude-idle")


def claude_list(idle_failure="stale-token", idle_used=40, idle_updated=NOW - 3 * 3600, idle_reset=NOW + 86400):
    return {
        "claude": {"activeAccountId": "active"},
        "rateLimits": {
            "claude": {
                "provider": "claude", "status": "ok", "updatedAt": (NOW - 5) * 1000,
                "session": {"usedPercent": 74, "resetsAt": (NOW + 3600) * 1000},
                "usageMetadata": {"readingAccount": {"accountId": "active"}},
            },
            "inactiveClaudeAccounts": [
                {"accountId": "active", "rateLimits": {"provider": "claude", "status": "ok",
                                                       "updatedAt": (NOW - 5) * 1000,
                                                       "session": {"usedPercent": 74, "resetsAt": None}}},
                {"accountId": "idle", "rateLimits": {
                    "provider": "claude", "status": "error", "updatedAt": idle_updated * 1000,
                    "error": "Claude usage updates the next time Claude runs.",
                    "session": {"usedPercent": 0, "resetsAt": None},
                    "weekly": {"usedPercent": idle_used, "resetsAt": idle_reset * 1000},
                    "usageMetadata": {"failureKind": idle_failure},
                }},
            ],
        },
    }


def failing_list(failing_top, other="stale-token", other_updated=NOW - 3 * 3600, failure_updated=NOW + 55):
    def row(failure_kind, updated):
        return {
            "provider": "claude", "status": "ok" if failure_kind is None else "error", "updatedAt": updated * 1000,
            "weekly": {"usedPercent": 40, "resetsAt": (NOW + 86400) * 1000},
            "usageMetadata": {"failureKind": failure_kind, "readingAccount": {"accountId": "idle"}},
        }

    failure, idle = row("auth", failure_updated), row(other, other_updated)
    top, listed = (failure, idle) if failing_top else (idle, failure)
    return {"claude": {}, "rateLimits": {
        "claude": top, "inactiveClaudeAccounts": [{"accountId": "idle", "rateLimits": listed}],
    }}


def check_claude(store, now=NOW, data=None, **kwargs):
    reader = OrcaUsage(CLAUDE, runner=PairedRunner(ok(data or claude_list(**kwargs))))
    check_accounts(store, CLAUDE, read_host=reader, now=now)
    return {row.key: row for row in store.list_accounts(now=now)}


class CheckerTest(TestCase):
    def setUp(self):
        self.store = self.new_store()
        self.config = {"accounts": {"example": {"agent": "codex", "hosts": ["local"]}}}
        self.key = AccountKey("local", "codex", "example")

    def new_store(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        return AccountsStore(Path(directory.name) / "accounts.sqlite3")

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
                raise ConnectionError("unreachable")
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
            raise ConnectionError("unreachable")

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
        self.store.record_sign_in_hold(self.key, at=21, until=50)
        self.store.record_sign_in_hold(self.key, at=30)
        read(49)
        self.assertEqual("sign-in required", self.store.list_accounts(now=49)[0].reason)
        read(51)
        self.assertTrue(self.store.list_accounts(now=51)[0].available)

    def test_idle_claude_account_stays_fresh_beside_the_active_one(self):
        rows = check_claude(self.store)
        self.assertEqual({ACTIVE, IDLE}, set(rows))
        for row in rows.values():
            self.assertTrue(row.available, row.reason)
            self.assertFalse(row.stale)
        self.assertEqual(NOW - 3 * 3600, rows[IDLE].observed_at)
        self.assertEqual(NOW, rows[IDLE].confirmed_at)
        self.assertEqual(40, rows[IDLE].windows[1].used_percent)
        rows = check_claude(self.store, now=NOW + 30 * 60)
        self.assertTrue(rows[IDLE].available, rows[IDLE].reason)

    def test_failed_claude_read_still_marks_the_account_unavailable_with_its_reason(self):
        rows = check_claude(self.store, idle_failure="auth")
        self.assertTrue(rows[ACTIVE].available)
        self.assertFalse(rows[IDLE].available)
        self.assertEqual("usage read failed: auth", rows[IDLE].reason)

    def test_idle_reading_never_clears_a_sign_in_hold(self):
        check_claude(self.store)
        self.store.record_sign_in_hold(IDLE, at=NOW + 1)
        rows = check_claude(self.store, now=NOW + 60)
        self.assertEqual("sign-in required", rows[IDLE].reason)

    def test_idle_reading_never_clears_an_active_quota_hold(self):
        check_claude(self.store)
        hold_for_quota(self.store, IDLE, resets_at=NOW + 7200, now=NOW + 1)
        rows = check_claude(self.store, now=NOW + 60)
        self.assertEqual("quota hold", rows[IDLE].reason)
        rows = check_claude(self.store, now=NOW + 7200)
        self.assertTrue(rows[IDLE].available, rows[IDLE].reason)

    def test_a_real_reading_older_than_the_last_idle_check_still_applies(self):
        check_claude(self.store)
        reading = UsageReading(NOW - 60, (UsageWindow("weekly", 55, NOW + 86400),))
        check_accounts(self.store, CLAUDE, read_host=lambda host: {("claude", "idle"): reading}, now=NOW + 30)
        row = {row.key: row for row in self.store.list_accounts(now=NOW + 30)}[IDLE]
        self.assertTrue(row.available, row.reason)
        self.assertEqual(NOW - 60, row.observed_at)
        self.assertEqual(reading.windows, row.windows)

    def test_an_older_idle_snapshot_keeps_newer_real_windows(self):
        real = UsageReading(NOW - 60, (UsageWindow("weekly", 55, NOW + 86400),))
        check_accounts(self.store, CLAUDE, read_host=lambda host: {("claude", "idle"): real}, now=NOW - 30)
        rows = check_claude(self.store)
        self.assertTrue(rows[IDLE].available, rows[IDLE].reason)
        self.assertEqual(NOW - 60, rows[IDLE].observed_at)
        self.assertEqual(real.windows, rows[IDLE].windows)

    def test_a_hold_recorded_during_the_read_survives_the_idle_reading(self):
        check_claude(self.store)
        reader = OrcaUsage(CLAUDE, runner=PairedRunner(ok(claude_list())))

        def read(host):
            self.store.record_sign_in_hold(IDLE, at=NOW + 10)
            hold_for_quota(self.store, IDLE, resets_at=NOW + 7200, now=NOW + 10)
            return reader(host)

        check_accounts(self.store, CLAUDE, read_host=read, now=NOW + 60)
        row = {row.key: row for row in self.store.list_accounts(now=NOW + 60)}[IDLE]
        self.assertEqual("sign-in required", row.reason)
        self.assertEqual(NOW + 7200, row.quota_until)

    def test_failed_read_after_an_idle_confirmation_names_the_confirmation_age(self):
        check_claude(self.store)
        check_accounts(self.store, CLAUDE, read_host=lambda host: {}, now=NOW + 20 * 60)
        row = {row.key: row for row in self.store.list_accounts(now=NOW + 20 * 60)}[IDLE]
        self.assertFalse(row.available)
        self.assertEqual("usage stale: 20m", row.reason)

    def test_the_same_idle_row_replayed_after_its_last_reset_goes_stale(self):
        row = check_claude(self.store)[IDLE]
        self.assertTrue(row.available, row.reason)
        after_reset = NOW + 86400
        self.assertFalse(row.current(after_reset))
        row = check_claude(self.store, now=after_reset)[IDLE]
        self.assertFalse(row.available)
        self.assertEqual("usage stale: 27h", row.reason)

    def test_a_genuine_failure_beside_an_idle_row_marks_the_account_stale(self):
        for failing_top in (True, False):
            with self.subTest(failing_top=failing_top):
                self.store = self.new_store()
                check_claude(self.store)
                row = check_claude(self.store, now=NOW + 60, data=failing_list(failing_top))[IDLE]
                self.assertFalse(row.available)
                self.assertTrue(row.stale)
                self.assertEqual("usage read failed: auth", row.reason)

    def test_a_recent_idle_snapshot_replayed_after_its_last_reset_goes_stale(self):
        for used, first in ((100, "quota exhausted"), (40, None)):
            with self.subTest(used=used):
                self.store = self.new_store()
                kwargs = {"idle_used": used, "idle_updated": NOW - 120, "idle_reset": NOW + 60}
                row = check_claude(self.store, **kwargs)[IDLE]
                self.assertEqual(first, row.reason)
                row = check_claude(self.store, now=NOW + 60, **kwargs)[IDLE]
                self.assertFalse(row.available)
                self.assertTrue(row.stale)
                self.assertEqual("usage stale: 3m", row.reason)

    def test_a_successful_read_clears_the_idle_confirmation(self):
        def read(observed, *, idle=False, now):
            reading = UsageReading(observed, (UsageWindow("weekly", 40, NOW + 50),), idle=idle)
            check_accounts(self.store, CLAUDE, read_host=lambda host: {("claude", "idle"): reading}, now=now)
            return {row.key: row for row in self.store.list_accounts(now=now)}[IDLE]

        read(NOW - 60, now=NOW - 30)
        self.assertEqual(NOW, read(NOW - 60, idle=True, now=NOW).confirmed_at)
        row = read(NOW + 10, now=NOW + 20)
        self.assertIsNone(row.confirmed_at)
        self.assertTrue(row.available, row.reason)
        later = {row.key: row for row in self.store.list_accounts(now=NOW + 100)}[IDLE]
        self.assertTrue(later.available, later.reason)

    def test_a_current_failure_beats_an_older_recent_success(self):
        for failing_top in (True, False):
            with self.subTest(failing_top=failing_top):
                self.store = self.new_store()
                data = failing_list(failing_top, other=None, other_updated=NOW + 50)
                self.assert_failed(data)

    def test_a_failure_with_no_usable_time_beats_a_recent_success(self):
        for failing_top in (True, False):
            with self.subTest(failing_top=failing_top):
                self.store = self.new_store()
                self.assert_failed(failing_list(failing_top, other=None, other_updated=NOW + 50, failure_updated=0))

    def assert_failed(self, data):
        with patch("fleet.accounts.usage.sources.time", return_value=NOW + 60):
            row = check_claude(self.store, now=NOW + 60, data=data)[IDLE]
        self.assertFalse(row.available)
        self.assertTrue(row.stale)
        self.assertEqual("usage read failed: auth", row.reason)
        check_accounts(self.store, CLAUDE, read_host=lambda host: {}, now=NOW + 90)
        row = {row.key: row for row in self.store.list_accounts(now=NOW + 90)}[IDLE]
        self.assertEqual("usage read failed: auth", row.reason)
        row = check_claude(self.store, now=NOW + 120)[IDLE]
        self.assertIsNone(row.failure)
        self.assertTrue(row.available, row.reason)
