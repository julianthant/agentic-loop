from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from fleet.accounts.usage import check_accounts
from fleet.accounts.usage.sources import OrcaUsage
from fleet.store.accounts import AccountKey, AccountsStore, Unreachable, UsageFailure, UsageReading, UsageWindow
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


def good(at, used=5):
    return UsageReading(at, (UsageWindow("session", used, None),))


class EvidenceOrderTest(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = AccountsStore(Path(directory.name) / "accounts.sqlite3")
        self.now = 0

    def publish(self, *readings):
        for reading in readings:
            self.now += 10
            self.store.record_pass({KEY: reading}, now=self.now)
        row, = self.store.list_accounts(now=200)
        return row

    def test_a_cached_older_success_does_not_clear_a_newer_failure_in_either_arrival_order(self):
        for order in ((good(100), UsageFailure("auth", 140), good(120)),
                      (good(100), good(120), UsageFailure("auth", 140))):
            with self.subTest(order=order):
                self.setUp()
                row = self.publish(*order)
                self.assertEqual(row.reason, "usage read failed: auth")
                self.assertTrue(self.publish(good(150)).available)

    def test_an_older_failure_does_not_replace_the_kind_of_a_newer_one(self):
        for order in ((UsageFailure("auth", 140), UsageFailure("error", 120)),
                      (UsageFailure("error", 120), UsageFailure("auth", 140))):
            with self.subTest(order=order):
                self.setUp()
                self.assertEqual(self.publish(good(100), *order).reason, "usage read failed: auth")

    def test_an_older_outage_keeps_the_newer_kind_and_is_not_a_new_hold(self):
        row = self.publish(good(100), Unreachable(140, "timeout"), Unreachable(120, "unreachable"))
        self.assertEqual((row.reason, getattr(row, "unreachable_kind", None)), ("unreachable", "timeout"))
        self.assertFalse(self.store.record_unreachable(KEY, at=130, kind="unreachable"))
        self.assertTrue(self.store.record_unreachable(KEY, at=150, kind="discovery timed out"))
        row, = self.store.list_accounts(now=200)
        self.assertEqual(getattr(row, "unreachable_kind", None), "discovery timed out")


class MixedKindOrderTest(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = AccountsStore(Path(directory.name) / "accounts.sqlite3")
        self.machine = {"accounts": {"example": {"agent": "codex", "hosts": ["local"]}}}
        self.now = 100
        self.publish(good(100))

    def publish(self, reading):
        self.now += 10
        check_accounts(self.store, self.machine, read_host=lambda host: {("codex", "example"): reading}, now=self.now)

    def record(self, reading):
        self.now += 10
        self.store.record_pass({KEY: reading}, now=self.now)

    def state(self):
        row, = self.store.list_accounts(now=200)
        return (row.reason, row.failure, row.unreachable_kind,
                self.store.check_state("usage_unreachable:local:codex")["result"])

    def test_an_older_provider_timeout_never_replaces_a_newer_ordinary_failure(self):
        self.publish(UsageFailure("sign-in", 140))
        before = self.state()
        self.publish(Unreachable(120, "timeout"))
        self.assertEqual(self.state(), before)
        self.assertEqual(before[:3], ("usage read failed: sign-in", "sign-in", None))
        self.assertFalse(self.store.record_unreachable(KEY, at=130, kind="timeout"))

    def test_an_older_ordinary_failure_never_lands_beside_a_newer_outage_in_either_arrival_order(self):
        ends = []
        for order in ((Unreachable(140, "timeout"), UsageFailure("auth", 120)),
                      (UsageFailure("auth", 120), Unreachable(140, "timeout"))):
            with self.subTest(order=order):
                self.setUp()
                for reading in order:
                    self.record(reading)
                ends.append(self.state()[:3])
        self.assertEqual(ends, [("unreachable", None, "timeout")] * 2)

    def test_only_a_newer_good_reading_lifts_an_outage_under_a_newer_failure(self):
        self.record(Unreachable(140, "timeout"))
        self.record(UsageFailure("auth", 150))
        self.assertEqual(self.state()[:3], ("unreachable", "auth", "timeout"))
        self.record(good(145))
        self.assertEqual(self.state()[:3], ("usage read failed: auth", "auth", None))


class BackoffRecoveryTest(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = AccountsStore(Path(directory.name) / "accounts.sqlite3")
        self.machine = {"accounts": {"example": {"agent": "codex", "hosts": ["local"]}}}
        self.reads = []

    def check(self, now, rows):
        def read(host):
            self.reads.append(now)
            return rows

        check_accounts(self.store, self.machine, read_host=read, now=now)
        row, = self.store.list_accounts(now=now)
        return row, self.store.check_state("usage_unreachable:local:codex")["result"]

    def test_cached_or_missing_data_keeps_the_failure_count_until_a_newer_good_reading(self):
        _, held = self.check(200, {("codex", "example"): Unreachable(200)})
        self.assertEqual((held["failures"], held["until"]), (1, 260))
        row, held = self.check(260, {("codex", "example"): good(150)})
        self.assertEqual(row.reason, "unreachable")
        self.assertEqual((held["failures"], held["until"]), (1, 260))
        row, held = self.check(261, {})
        self.assertEqual(row.reason, "unreachable")
        self.assertEqual((held["failures"], held["until"]), (1, 261))
        row, held = self.check(380, {("codex", "example"): Unreachable(380)})
        self.assertEqual((held["failures"], held["until"]), (2, 500))
        self.check(499, {})
        row, held = self.check(500, {("codex", "example"): good(500)})
        self.assertEqual(self.reads, [200, 260, 261, 380, 500])
        self.assertTrue(row.available, row.reason)
        self.assertEqual(held["failures"], 0)


class FailureEntryPointTest(TestCase):
    def test_a_paired_transport_timeout_is_recorded_as_a_timeout(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        store = AccountsStore(Path(directory.name) / "accounts.sqlite3")
        machine = {"accounts": {"example": {"agent": "codex", "hosts": ["local"]}}}
        check_accounts(store, machine, read_host=OrcaUsage(machine, runner=lambda argv, timeout: (124, "")), now=100)
        row, = store.list_accounts(now=100)
        self.assertEqual((row.reason, getattr(row, "unreachable_kind", None)), ("unreachable", "timeout"))

    def test_a_malformed_stale_token_row_keeps_its_source_time(self):
        data = {"rateLimits": {"inactiveClaudeAccounts": [{"accountId": "idle", "rateLimits": {
            "provider": "claude", "status": "error", "updatedAt": 16000, "weekly": {"usedPercent": "x"},
            "usageMetadata": {"failureKind": "stale-token"}}}]}}
        machine = {"accounts": {"local_host": "this-machine"}}
        reading = OrcaUsage(machine, runner=PairedRunner(ok(data)))("this-machine")[("claude", "idle")]
        self.assertEqual((reading, getattr(reading, "observed_at", None)), (UsageFailure("stale-token"), 16))


class RejectedTransportOutageTest(TestCase):
    def test_a_timeout_older_than_a_committed_good_reading_schedules_no_host_backoff(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        store = AccountsStore(Path(directory.name) / "accounts.sqlite3")
        machine = {"accounts": {"example": {"agent": "codex", "hosts": ["local"]}}}
        seen = []

        def older_pass_commits_first(host):
            check_accounts(store, machine, read_host=lambda host: {("codex", "example"): good(140)}, now=90)
            seen.append(store.check_state("usage_unreachable:local")["result"])
            raise TimeoutError("timed out")

        check_accounts(store, machine, read_host=older_pass_commits_first, now=100, clock=Clock(130))
        row, = store.list_accounts(now=150)
        self.assertTrue(row.available, row.reason)
        self.assertEqual(store.check_state("usage_unreachable:local")["result"], seen[0])
        reads = []
        check_accounts(store, machine, read_host=lambda host: reads.append(host) or {}, now=150)
        self.assertEqual(reads, ["local"])
