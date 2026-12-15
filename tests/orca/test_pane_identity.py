import unittest
from unittest.mock import Mock, patch

from fleet.orca import OrcaError
from fleet.orca.launch import listing_absent, pane_verified, stopped

PANE = "tab_a:leaf_a"
ROW = {"handle": "term_a", "tabId": "tab_a", "leafId": "leaf_a", "executionHostId": "host-a"}
PEER = {"handle": "term_b", "tabId": "tab_b", "leafId": "leaf_b", "executionHostId": "host-a"}


def listing(*rows, **changes):
    return {"hostScope": {"hostIds": ["host-a"], "omittedHostIds": []}, "terminals": list(rows),
            "truncated": False} | changes


class PaneVerifiedTest(unittest.TestCase):
    def verified(self, value, handle="term_a", pane=PANE, host="host-a"):
        return pane_verified(value, handle, pane, host)

    def test_a_complete_scoped_listing_verifies_the_pane_without_a_recorded_key(self):
        self.assertTrue(self.verified(listing(ROW, PEER)))
        self.assertTrue(self.verified(listing(ROW | {"recordedPaneKey": PANE})))

    def test_conflicting_or_incomplete_evidence_never_verifies(self):
        cases = {
            "conflicting key": listing(ROW | {"recordedPaneKey": "tab_a:other"}),
            "conflicting tab": listing(ROW | {"recordedPaneKey": PANE, "leafId": "other"}),
            "changed handle": listing(ROW | {"handle": "term_new"}),
            "wrong host": listing(ROW | {"executionHostId": "host-b"}),
            "missing host": listing({key: value for key, value in ROW.items() if key != "executionHostId"}),
            "duplicate pane": listing(ROW, ROW | {"handle": "term_new"}),
            "duplicate handle": listing(ROW, PEER | {"handle": "term_a"}),
            "pane under a peer key": listing(ROW, PEER | {"recordedPaneKey": PANE}),
            "malformed row": listing(ROW, None),
            "colon in tab": listing(ROW | {"tabId": "tab:a", "leafId": "a"}),
            "blank leaf": listing(ROW | {"leafId": " "}),
            "missing leaf": listing({key: value for key, value in ROW.items() if key != "leafId"}),
            "truncated": listing(ROW, truncated=True),
            "omitted host": listing(ROW, hostScope={"hostIds": ["host-a"], "omittedHostIds": ["host-a"]}),
            "unscoped host": listing(ROW, hostScope={"hostIds": ["host-b"]}),
            "no scope": {"terminals": [ROW]},
            "no rows": listing(),
            "terminals not a list": listing(terminals={}),
            "not a listing": None,
        }
        for name, value in cases.items():
            with self.subTest(name):
                self.assertFalse(self.verified(value))

    def test_missing_recorded_identity_never_verifies(self):
        for field in ("handle", "pane", "host"):
            with self.subTest(field):
                self.assertFalse(self.verified(listing(ROW), **{field: None}))


class PaneAbsenceTest(unittest.TestCase):
    def test_a_live_pane_under_a_new_handle_is_never_absent(self):
        moved = listing(ROW | {"handle": "term_new"})
        self.assertFalse(listing_absent(moved, "term_a", PANE, "host-a", None))
        self.assertFalse(listing_absent(moved, "term_a", PANE, "host-a", "launch-a", require_identity=True))
        self.assertTrue(listing_absent(listing(PEER), "term_a", PANE, "host-a", None))

    def test_stop_is_unconfirmed_while_the_pane_is_listed_under_any_handle(self):
        gone = OrcaError("gone", "terminal_not_found")
        orca = Mock()
        with patch("fleet.loop.run.ownership.guarded_close", side_effect=gone):
            orca.call.return_value = listing(ROW | {"handle": "term_new"})
            self.assertFalse(stopped(orca, "/w", "term_a", PANE, "host-a"))
            orca.call.return_value = listing(PEER, truncated=True)
            self.assertFalse(stopped(orca, "/w", "term_a", PANE, "host-a"))
            orca.call.return_value = listing(PEER)
            self.assertFalse(stopped(orca, "/w", "term_a", PANE, None))
            self.assertTrue(stopped(orca, "/w", "term_a", PANE, "host-a"))
