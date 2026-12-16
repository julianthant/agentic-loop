import tempfile
import unittest
from pathlib import Path

from fleet.store import LeaseSession, StoreError, coder_sessions, open_project, record_session_base
from fleet.store.accounts import AccountsStore
from fleet.store.authors import history_gap
from fleet.store.review_history import Proof, recover_bases

REPO = "example/project"
FIRST = LeaseSession("ctx_first", "first-pane", "mac", "", "codex/sol/medium", "normal")
NEXT = LeaseSession("ctx_next", "next-pane", "mac", "", "claude/opus/medium", "normal")
LAST = LeaseSession("ctx_last", "last-pane", "mac", "", "codex/sol/medium", "normal")
A, B, HEAD = "a" * 40, "b" * 40, "c" * 40


class HistoryGapTest(unittest.TestCase):
    def test_names_the_session_that_blocks_review_by_position(self):
        sessions = [{"base": A}, {"base": B}, {"base": HEAD}]
        cases = (
            ([], {}, "no coder session is recorded"),
            ([{"base": A}, {"base": None}, {"base": None}], {}, "coder sessions 2, 3 of 3 have no recorded starting commit"),
            ([{"base": A}, {"base": None}], {}, "coder session 2 of 2 has no recorded starting commit"),
            (sessions, {A: False, B: None, HEAD: True}, "Git cannot compare the starting commit of coder session 2 of 3"),
            (sessions, {A: True, B: True, HEAD: True}, "coder session 1 of 3 already started from this commit"),
            (sessions, {A: False, B: True, HEAD: False},
             "coder session 3 of 3 started without a commit that an earlier session already had"),
            (sessions, {A: False, B: False, HEAD: True}, None),
        )
        for history, contains, expected in cases:
            with self.subTest(expected):
                self.assertEqual(history_gap(history, contains.get), expected)


class RecoverBasesTest(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.database = directory / "project.sqlite3"
        self.accounts = AccountsStore(directory / "accounts.sqlite3")
        with open_project(self.database) as store:
            store.open_lease(1, "coder", repository=REPO, stage="Coding", session=FIRST)
            store.replace_session(1, "coder", NEXT)
            store.replace_session(1, "coder", LAST)
            record_session_base(store, 1, FIRST.dispatch, A)

    def recover(self, prove, expected="proof"):
        with open_project(self.database) as store:
            return self.accounts.reservations(recover_bases, store, self.database, REPO, 1, HEAD, expected, prove)

    def bases(self):
        with open_project(self.database) as store:
            return [row["base"] for row in coder_sessions(store, 1)]

    def test_one_base_that_cannot_be_written_leaves_every_base_and_receipt_unwritten(self):
        proof = Proof("proof", {NEXT.dispatch: B, FIRST.dispatch: B}, {})
        with self.assertRaises(StoreError):
            self.recover(lambda history: proof)
        self.assertEqual(self.bases(), [A, None, None])

        self.assertTrue(self.recover(lambda history: Proof("proof", {NEXT.dispatch: B, LAST.dispatch: B}, {})))
        self.assertEqual(self.bases(), [A, B, B])

    def test_a_repeat_returns_the_receipt_without_proving_again(self):
        self.assertTrue(self.recover(lambda history: Proof("proof", {NEXT.dispatch: B, LAST.dispatch: B}, {})))
        self.assertFalse(self.recover(lambda history: self.fail("the receipt already settles this")))
        self.assertEqual(self.bases(), [A, B, B])

    def test_a_proof_that_differs_from_the_expected_one_writes_nothing(self):
        with self.assertRaisesRegex(StoreError, "changed since the inspection"):
            self.recover(lambda history: Proof("other", {NEXT.dispatch: B, LAST.dispatch: B}, {}))
        self.assertEqual(self.bases(), [A, None, None])


if __name__ == "__main__":
    unittest.main()
