from itertools import product
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from fleet.accounts.usage import check_accounts
from fleet.store.accounts import AccountKey, AccountsStore, Unreachable, UsageFailure, UsageReading, UsageWindow

KEY = AccountKey("local", "codex", "example")
OTHER = AccountKey("local", "codex", "other")
AGENT = "usage_unreachable:local:codex"
PENDING = {"failures": 1, "until": 95, "checked_at": 95, "probed_at": 35}
KINDS = {
    "good": lambda at: UsageReading(at, (UsageWindow("session", 5, None),)),
    "sign-in": lambda at: UsageFailure("sign-in", at),
    "failure": lambda at: UsageFailure("auth", at),
    "outage": lambda at: Unreachable(at, "timeout"),
}
ALONE = {
    "good": (True, None, None, None),
    "sign-in": (False, "usage read failed: sign-in", "sign-in", None),
    "failure": (False, "usage read failed: auth", "auth", None),
    "outage": (False, "unreachable", None, "timeout"),
}
UNDER_OUTAGE = {
    "sign-in": (False, "unreachable", "sign-in", "timeout"),
    "failure": (False, "unreachable", "auth", "timeout"),
}


def good(at):
    return KINDS["good"](at)


class Store:
    def __init__(self, case, *names):
        directory = TemporaryDirectory()
        case.addCleanup(directory.cleanup)
        self.store = AccountsStore(Path(directory.name) / "accounts.sqlite3")
        self.machine = {"accounts": {name: {"agent": "codex", "hosts": ["local"]} for name in names}}

    def check(self, rows, now, *, during=None):
        def read(host):
            if during:
                during()
            return {("codex", key.account): reading for key, reading in rows.items()}

        check_accounts(self.store, self.machine, read_host=read, now=now)

    def state(self, key=KEY):
        row, = [row for row in self.store.list_accounts(now=200) if row.key == key]
        return row.available, row.reason, row.failure, row.unreachable_kind

    def backoff(self, kind=AGENT):
        return self.store.check_state(kind)["result"]


class EvidenceClockTableTest(TestCase):
    def test_every_ordered_pair_of_evidence_kinds_in_both_arrival_orders_and_ties(self):
        for (older, newer), arrival, starts in product(product(KINDS, KINDS), ("in order", "newer first", "tie"),
                                                       ((105, 110), (110, 105))):
            with self.subTest(older=older, newer=newer, arrival=arrival, starts=starts):
                times = {"in order": (140, 150), "newer first": (150, 140), "tie": (140, 140)}[arrival]
                first, second = (older, newer) if arrival != "newer first" else (newer, older)
                accounts = Store(self, "example")
                accounts.check({KEY: good(100)}, 90)
                accounts.store.record_check(AGENT, PENDING)
                committed = []

                def first_pass():
                    accounts.check({KEY: KINDS[first](times[0])}, starts[1])
                    committed.append(accounts.backoff())

                accounts.check({KEY: KINDS[second](times[1])}, starts[0], during=first_pass)
                if arrival == "in order":
                    expected = UNDER_OUTAGE.get(second) if first == "outage" else None
                    self.assertEqual(accounts.state(), expected or ALONE[second])
                else:
                    self.assertEqual(accounts.state(), ALONE[first])
                    self.assertEqual(accounts.backoff(), committed[0])

    def test_a_sign_in_hold_follows_the_same_clock(self):
        accounts = Store(self, "example")
        accounts.check({KEY: good(150)}, 90)
        self.assertFalse(accounts.store.record_sign_in_hold(KEY, at=140, until=900))
        self.assertFalse(accounts.store.record_sign_in_hold(KEY, at=150, until=900))
        self.assertTrue(accounts.state()[0])
        self.assertTrue(accounts.store.record_sign_in_hold(KEY, at=160, until=900))
        accounts.check({KEY: good(155)}, 95)
        self.assertEqual(accounts.state()[:2], (False, "sign-in required"))


class PassStartTest(TestCase):
    def test_a_later_started_healthy_pass_committing_first_keeps_the_newer_timeout_and_its_backoff(self):
        accounts = Store(self, "example")
        accounts.check({KEY: good(90)}, 80)
        accounts.store.record_check(AGENT, PENDING)
        accounts.check({KEY: Unreachable(130, "timeout")}, 100,
                       during=lambda: accounts.check({KEY: good(120)}, 110))
        self.assertEqual(accounts.state(), ALONE["outage"])
        self.assertEqual((accounts.backoff()["failures"], accounts.backoff()["until"]), (1, 160))
        self.assertEqual(accounts.store.last_checked_at(), 110)

    def test_a_rejected_transport_timeout_leaves_a_nonzero_counter_unchanged(self):
        accounts = Store(self, "example")
        accounts.check({KEY: good(90)}, 80)
        pending = {"failures": 2, "until": 95, "checked_at": 95, "probed_at": 0}
        accounts.store.record_check("usage_unreachable:local", pending)

        def timeout(host):
            accounts.store.record_pass({KEY: good(140)}, now=110)
            raise TimeoutError("timed out")

        check_accounts(accounts.store, accounts.machine, read_host=timeout, now=100, clock=lambda: 130)
        self.assertTrue(accounts.state()[0])
        self.assertEqual(accounts.backoff("usage_unreachable:local"), pending)

    def test_a_stale_roster_does_not_restore_a_removed_account(self):
        accounts = Store(self, "example", "other")
        accounts.check({KEY: good(90), OTHER: good(90)}, 80)

        def removal():
            accounts.machine = {"accounts": {"example": {"agent": "codex", "hosts": ["local"]}}}
            accounts.check({KEY: good(120)}, 110)

        accounts.check({KEY: good(130), OTHER: good(130)}, 100, during=removal)
        self.assertEqual([row.key for row in accounts.store.list_accounts(now=200)], [KEY])
        self.assertEqual(accounts.state(), ALONE["good"])


class ProviderGroupTest(TestCase):
    def test_a_rejected_outage_does_not_arm_provider_backoff_for_a_healthy_account(self):
        accounts = Store(self, "example", "other")
        accounts.check({KEY: good(100), OTHER: good(140)}, 90)
        accounts.check({KEY: Unreachable(130, "timeout"), OTHER: Unreachable(130, "timeout")}, 150)
        self.assertEqual(accounts.state(KEY), ALONE["outage"])
        self.assertTrue(accounts.state(OTHER)[0])
        held = accounts.backoff()
        self.assertFalse(held and held.get("failures"))
        reads = []
        check_accounts(accounts.store, accounts.machine, read_host=lambda host: reads.append(host) or {}, now=151)
        self.assertEqual(reads, ["local"])

    def test_outages_accepted_for_the_whole_group_arm_provider_backoff(self):
        accounts = Store(self, "example", "other")
        accounts.check({KEY: good(100), OTHER: good(100)}, 90)
        accounts.check({KEY: Unreachable(130, "timeout"), OTHER: Unreachable(130, "timeout")}, 150)
        self.assertEqual(accounts.backoff()["failures"], 1)
