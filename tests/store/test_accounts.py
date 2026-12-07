from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from fleet.accounts.usage import check_accounts, hold_for_quota
from fleet.store.accounts import AccountKey, AccountsStore, UsageFailure, UsageReading, UsageWindow

KEY = AccountKey("local", "codex", "example")
CONFIG = {"accounts": {"example": {"agent": "codex", "hosts": ["local"]}}}
EXHAUSTED = (UsageWindow("weekly", 100, 900),)


class FailureReasonTest(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = AccountsStore(Path(directory.name) / "accounts.sqlite3")

    def check(self, reading, now):
        check_accounts(self.store, CONFIG, read_host=lambda host: {("codex", "example"): reading}, now=now)
        row, = self.store.list_accounts(now=now)
        return row

    def test_a_current_failure_is_named_before_retained_exhaustion(self):
        self.assertEqual("quota exhausted", self.check(UsageReading(10, EXHAUSTED), 20).reason)
        row = self.check(UsageFailure("network"), 30)
        self.assertEqual("network", row.failure)
        self.assertEqual("usage read failed: network", row.reason)
        row = self.check(UsageReading(35, EXHAUSTED), 40)
        self.assertIsNone(row.failure)
        self.assertEqual("quota exhausted", row.reason)

    def test_holds_still_come_before_a_failure(self):
        self.check(UsageReading(10, (UsageWindow("weekly", 20, 900),)), 20)
        hold_for_quota(self.store, KEY, resets_at=500, now=21)
        self.assertEqual("quota hold", self.check(UsageFailure("network"), 30).reason)
        self.store.record_sign_in_hold(KEY, now=31)
        self.assertEqual("sign-in required", self.check(UsageFailure("network"), 40).reason)
