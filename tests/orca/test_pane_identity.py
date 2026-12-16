import unittest
from unittest.mock import Mock, patch

from fleet.orca import OrcaError
from fleet.loop.run.terminal_proof import Verdict, worker_verdict
from fleet.orca.launch import WorkerTerminalGone, listing_absent, pane_verified, stopped, worker_terminal

PANE = "tab_a:leaf_a"
ROW = {"handle": "term_a", "tabId": "tab_a", "leafId": "leaf_a", "executionHostId": "host-a"}
PEER = {"handle": "term_b", "tabId": "tab_b", "leafId": "leaf_b", "executionHostId": "host-a"}
HANDLE_ONLY = {"handle": "term_new", "executionHostId": "host-a"}
INCOMPLETE = (
    {}, {"handle": "term_new", "tabId": "tab_a"}, {"handle": " "}, {"handle": "term_b", "recordedPaneKey": ""},
    HANDLE_ONLY, HANDLE_ONLY | {"tabId": None, "leafId": None},
)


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
            "empty row": listing(ROW, {}),
            "half pane": listing(ROW, {"handle": "term_new", "tabId": "tab_a"}),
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

    def test_malformed_metadata_cannot_verify_a_match_or_prove_an_exit(self):
        worker = {"dispatch": "launch-a", "host": "mac", "terminal": "term_a", "pane": PANE, "worktree": "/w",
                  "execution_host": "host-a"}
        orca = Mock()
        orca.show_terminal.side_effect = OrcaError("stale", "terminal_handle_stale")
        for change in (
            {"hostScope": {"hostIds": ["host-a", None]}},
            {"hostScope": {"hostIds": ["host-a"], "omittedHostIds": [None]}},
            {"hostScope": {"hostIds": ["host-a", " "]}},
            {"hostScope": {"hostIds": ["host-a"], "omittedHostIds": [""]}},
            {"truncated": []}, {"truncated": 0}, {"truncated": None},
        ):
            with self.subTest(change=change):
                self.assertFalse(self.verified(listing(ROW, **change)))
                self.assertFalse(self.verified(listing(ROW | {"recordedPaneKey": PANE}, **change)))
                orca.call.return_value = listing(**change)
                self.assertIs(worker_verdict(orca, worker), Verdict.UNKNOWN)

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

    def test_opaque_panes_and_distinct_dispatches_keep_their_legacy_proof(self):
        self.assertTrue(listing_absent(listing(HANDLE_ONLY), "term_a", "opaque", "host-a", None))
        peer = listing(HANDLE_ONLY | {"dispatchId": "ctx_other"})
        self.assertTrue(listing_absent(peer, "term_a", PANE, None, "launch-a", require_identity=True))

    def test_incomplete_rows_never_prove_absence_or_a_stop(self):
        gone = OrcaError("gone", "terminal_not_found")
        orca = Mock()
        for row in INCOMPLETE:
            with self.subTest(row=row):
                self.assertFalse(pane_verified(listing(ROW, row), "term_a", PANE, "host-a"))
                self.assertFalse(listing_absent(listing(row), "term_a", PANE, "host-a", None))
                self.assertFalse(listing_absent(listing(PEER, row), "term_a", PANE, "host-a", "launch-a"))
                orca.call.return_value = listing(row)
                with patch("fleet.loop.run.ownership.guarded_close", side_effect=gone):
                    self.assertFalse(stopped(orca, "/w", "term_a", PANE, "host-a"))

    def test_a_stale_worker_beside_incomplete_rows_is_never_gone(self):
        worker = {"dispatch": "launch-a", "host": "mac", "terminal": "term_a", "pane": PANE, "worktree": "/w",
                  "execution_host": "host-a"}
        orca = Mock()
        orca.show_terminal.side_effect = OrcaError("stale", "terminal_handle_stale")
        for row in INCOMPLETE:
            with self.subTest(row=row):
                orca.call.return_value = listing(row)
                self.assertIs(worker_verdict(orca, worker), Verdict.UNKNOWN)
        orca.call.return_value = listing(PEER | {"dispatchId": "ctx_b"})
        self.assertIs(worker_verdict(orca, worker), Verdict.GONE)


class HostlessLaunchTest(unittest.TestCase):
    def test_a_hostless_launch_keeps_the_strict_dispatch_check(self):
        started = {"dispatch": "launch-a", "terminal": "term_a", "pane": PANE, "execution_host": None}
        orca = Mock()
        orca.call.return_value = listing(PEER, hostScope={"hostIds": ["host-b"]})
        with self.assertRaises(OrcaError) as raised, worker_terminal(orca, "/w", started):
            raise OrcaError("gone", "terminal_not_found")
        self.assertNotIsInstance(raised.exception, WorkerTerminalGone)
        self.assertEqual(raised.exception.code, "pane_unconfirmed")
        orca.call.return_value = listing(PEER | {"dispatchId": "ctx_b"}, hostScope={"hostIds": ["host-b"]})
        with self.assertRaises(WorkerTerminalGone), worker_terminal(orca, "/w", started):
            raise OrcaError("gone", "terminal_not_found")
