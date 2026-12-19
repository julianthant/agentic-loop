from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from fleet.accounts.pick import pick_seat
from fleet.store import unserved
from fleet.store.accounts import AccountKey, AccountsStore, UsageReading

KEY = AccountKey("local", "codex", "example")
OTHER = AccountKey("local", "codex", "spare")
ROUTE = "codex/gpt-astra/medium"


class UnservedModelTest(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = AccountsStore(Path(directory.name) / "accounts.sqlite3")
        self.store.record_pass({KEY: UsageReading(90, ()), OTHER: UsageReading(90, ())}, now=90)

    def record(self, at=100):
        self.store.reservations(unserved.record, KEY, "gpt-astra", served="gpt-terra", repository="owner/repo",
                                issue=4, role="reviewer", at=at)

    def models(self, now):
        return {row.key.account: row.unserved_models for row in self.store.list_accounts(now=now)}

    def test_a_recorded_model_holds_until_it_expires(self):
        self.record()
        self.assertEqual(self.models(200), {"example": ("gpt-astra",), "spare": ()})
        [listed] = self.store.reservations(unserved.listed, 200)
        self.assertEqual((listed["account"], listed["model"], listed["session_model"], listed["until"]),
                         ("example", "gpt-astra", "gpt-terra", 100 + unserved.UNSERVED_HOLD))
        self.assertEqual(self.models(100 + unserved.UNSERVED_HOLD), {"example": (), "spare": ()})
        self.assertEqual(self.store.reservations(unserved.listed, 100 + unserved.UNSERVED_HOLD), [])

    def test_a_session_that_runs_the_model_clears_the_hold(self):
        self.record()
        self.store.reservations(unserved.clear, KEY, "gpt-astra")
        self.assertEqual(self.models(200)["example"], ())

    def test_seat_choice_skips_the_account_for_that_model_only(self):
        self.record()
        accounts = self.store.list_accounts(now=100)
        tiers = {"normal": [ROUTE]}
        pick = pick_seat("normal", "backend", "coder", tiers, accounts, (), now=100)
        self.assertEqual(pick.account, OTHER)
        held = [row for row in accounts if row.key == KEY]
        pick = pick_seat("normal", "backend", "coder", tiers, held, (), now=100)
        self.assertIsNone(pick.route)
        self.assertEqual(pick.wait_reasons, (f"{ROUTE}: example: does not serve gpt-astra",))
        other = pick_seat("normal", "backend", "coder", {"normal": ["codex/gpt-sol/medium"]}, held, (), now=100)
        self.assertEqual(other.account, KEY)
