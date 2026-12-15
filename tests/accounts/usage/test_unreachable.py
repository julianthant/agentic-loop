from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from fleet.accounts.usage import check_accounts, provider_unreachable
from fleet.accounts.usage.sources import OrcaUsage
from fleet.store.accounts import AccountKey, AccountsStore, Unreachable, UsageReading, UsageWindow
from tests.orca.support import PairedRunner, ok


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
            raise ConnectionError("chatgpt.com unreachable")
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
        self.reads = []

    def orca(self, host, names, row):
        self.rows[host] = {"rateLimits": {"inactiveCodexAccounts": [
            {"accountId": name, "rateLimits": row} for name in names]}}

    def read(self, host):
        self.reads.append(host)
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
        self.assertEqual(self.reads, ["mac", "pc", "pc"] * 6)
        rows, held = self.check(now, down_ok=True)
        self.assertTrue(rows["down-1"].available, rows["down-1"].reason)
        self.assertEqual(held["failures"], 0)
        self.assertEqual(self.reads[-2:], ["mac", "pc"])

    def test_a_mixed_host_is_read_for_its_due_provider_and_keeps_the_held_one_unreachable(self):
        self.machine["accounts"]["claude-mac"] = {"agent": "claude", "hosts": ["mac"]}
        claude = {"inactiveClaudeAccounts": [{"accountId": "claude-mac", "rateLimits": {
            "status": "ok", "updatedAt": 0, "session": {"usedPercent": 5, "resetsAt": None}}}]}

        def read(host):
            self.reads.append(host)
            if host == "mac":
                claude["inactiveClaudeAccounts"][0]["rateLimits"]["updatedAt"] = self.now * 1000
                self.rows["mac"]["rateLimits"].update(claude)
            return OrcaUsage(self.machine, runner=lambda argv, timeout: ok(self.rows[host]))("mac")

        self.read = read
        self.now = 1000
        rows, held = self.check(1000)
        self.assertEqual(rows["down-1"].reason, "unreachable")
        self.now = 1030
        rows, _ = self.check(1030, down_ok=True)
        self.assertEqual(self.reads, ["mac", "pc", "mac", "pc"])
        self.assertEqual(rows["down-1"].reason, "unreachable")
        self.assertTrue(rows["claude-mac"].available, rows["claude-mac"].reason)
        self.assertEqual(rows["claude-mac"].observed_at, 1030)


class OrderedOutageTest(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = AccountsStore(Path(directory.name) / "accounts.sqlite3")
        self.machine = {"accounts": {"example": {"agent": "codex", "hosts": ["local"]}}}
        self.key = AccountKey("local", "codex", "example")
        self.reads = []

    def check(self, now, reading):
        def read(host):
            self.reads.append(now)
            return reading() if callable(reading) else {("codex", "example"): reading}

        check_accounts(self.store, self.machine, read_host=read, now=now)
        row, = self.store.list_accounts(now=now)
        return row, self.store.check_state("usage_unreachable:local:codex")["result"]

    def test_a_failed_pass_that_finishes_after_a_healthy_one_writes_no_backoff(self):
        def failing_while_a_newer_check_runs():
            self.check(110, UsageReading(110, (UsageWindow("session", 5, None),)))
            return {("codex", "example"): Unreachable(100)}

        self.check(100, failing_while_a_newer_check_runs)
        row, held = self.check(120, UsageReading(120, (UsageWindow("session", 5, None),)))
        self.assertEqual(self.reads, [100, 110, 120])
        self.assertIsNone(held)
        self.assertTrue(row.available, row.reason)

    def test_a_good_reading_after_the_failure_recovers_even_though_skips_came_later(self):
        row, held = self.check(100, Unreachable(100))
        self.assertEqual(held["until"], 160)
        row, _ = self.check(130, Unreachable(130))
        self.assertEqual(self.reads, [100])
        self.assertEqual(row.reason, "unreachable")
        row, held = self.check(160, UsageReading(120, (UsageWindow("session", 5, None),)))
        self.assertEqual(self.reads, [100, 160])
        self.assertTrue(row.available, row.reason)
        self.assertEqual(held["failures"], 0)

    def test_a_cached_error_older_than_a_good_reading_keeps_it_usable_and_starts_no_backoff(self):
        self.check(150, UsageReading(150, (UsageWindow("session", 5, None),)))
        row, held = self.check(160, Unreachable(140))
        self.assertTrue(row.available, row.reason)
        self.assertFalse(row.stale)
        self.assertIsNone(held)
        self.check(170, UsageReading(170, (UsageWindow("session", 5, None),)))
        self.assertEqual(self.reads, [150, 160, 170])


class OutageTextTest(TestCase):
    def test_orca_outage_prefixes_on_a_terminal_line_read_as_unreachable_but_quoted_prose_does_not(self):
        for line in ("account/read failed: workspace routing discovery timed out",
                     "\x1b[31m■ Refresh failed: RPC timeout\x1b[0m"):
            with self.subTest(line=line):
                self.assertTrue(provider_unreachable(f"working\n{line}\n", screen=True))
        for line in ('The log said "account/read failed: workspace routing discovery timed out"',
                     "> Refresh failed: RPC timeout",
                     "I saw Refresh failed: RPC timeout earlier"):
            with self.subTest(line=line):
                self.assertFalse(provider_unreachable(line, screen=True))

    def test_an_undated_structured_timeout_is_unreachable_at_the_probe_time(self):
        data = {"rateLimits": {"inactiveCodexAccounts": [{"accountId": "down", "rateLimits": {
            "status": "error", "error": "account/read failed: workspace routing discovery timed out"}}]}}
        machine = {"accounts": {"local_host": "this-machine"}}
        with patch("fleet.accounts.usage.sources.time", return_value=4321.0):
            readings = OrcaUsage(machine, runner=PairedRunner(ok(data)))("this-machine")
        self.assertEqual(readings[("codex", "down")], Unreachable(4321.0))
        self.assertEqual(getattr(readings[("codex", "down")], "kind", None), "discovery timed out")
