import os
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from fleet.orca.worker_environment import lease_environment, write_environment
from fleet.store import open_project, seats
from fleet.store.accounts import AccountsStore
from tests.cli import test_handoff, test_release, test_restart_residue, test_review
from tests.cli.controls_support import ControlsCase, REPO


def stale(accounts, database, terminal):
    values = lease_environment(REPO, 99, "coder", database)
    write_environment(accounts, terminal, values | {"FLEET_DISPATCH_ID": "stale"})


class RecoveryCommandsTest(ControlsCase):
    handoff = test_handoff.HandoffTest.handoff
    strand_handoff = test_restart_residue.RestartResidueTest.strand_handoff

    def retained_binding(self):
        stale(self.accounts, self.database, "old-pane")
        self.enterContext(patch.dict(os.environ, {"ORCA_TERMINAL_HANDLE": "old-pane"}))

    def test_stranded_restart_ignores_a_retained_binding_and_keeps_the_answer(self):
        self.strand_handoff()
        self.retained_binding()
        self.assertEqual(self.fleet("restart", "7")[::2], (0, ""))
        self.assertIn("Keep this answer.", self.starts()[-1]["brief"])
        self.assertNotEqual(os.environ.get("FLEET_DISPATCH_ID"), "stale")

    def test_explicit_start_handoff_and_release_do_not_export_a_stale_binding(self):
        self.allow_successor()
        self.retained_binding()
        self.assertEqual(self.fleet("start", "7")[0], 0)
        [old] = self.leases()
        self.assertEqual(self.handoff(dispatch=old.session.dispatch)[::2], (0, ""))
        self.assertNotEqual(self.leases()[0].session.dispatch, old.session.dispatch)
        with patch("fleet.cli.release.GitHub"):
            self.assertEqual(self.fleet(*test_release.ARGS)[::2], (0, ""))
        self.assertEqual(self.leases(), [])
        self.assertNotEqual(os.environ.get("FLEET_DISPATCH_ID"), "stale")

    def test_handoff_leaves_a_terminal_reclaimed_after_transfer_running(self):
        self.allow_successor()
        self.assertEqual(self.fleet("start", "7")[0], 0)
        [old] = self.leases()
        other = self.root / "other.sqlite3"
        with open_project(other):
            self.accounts.reservations(seats.serve, [self.database, other])

        def claim(*args):
            self.assertEqual(self.orca.workers[0]["state"], "stopped")
            self.assertNotEqual(self.leases()[0].session, old.session)
            with open_project(other) as store:
                store.open_lease(8, "coder", repository="team/other", stage="Coding",
                                 session=replace(old.session, dispatch="other"))
            self.orca.workers.append({"dispatchId": "other", "terminal": old.session.terminal, "state": "ready"})

        with patch.object(self.tracking, "write_card", claim):
            self.assertEqual(self.handoff(dispatch=old.session.dispatch)[::2], (0, ""))
        self.assertEqual(len(self.live_workers()), 2)
        self.assertIsNotNone(self.accounts.read_worker_environment(old.session.terminal))
        self.assertEqual([(name, fields) for name, fields in self.orca.calls if name in ("stop_worker", "close_terminal")],
                         [("stop_worker", {"dispatch": old.session.dispatch, "terminal": old.session.terminal})])


class ReviewerStartTest(test_review.CommandCase):
    def test_current_coder_starts_unleased_reviewer_despite_obsolete_binding(self):
        stale(AccountsStore(Path(self.config) / "accounts.sqlite3"), Path(self.config) / "project.sqlite3", "pane-coder")
        code, message = self.invoke("review", test_review.SHA)
        self.assertEqual(code, 0, message)
        self.assertIn("reviewer", [row["role"] for row in self.tracking.leases])


class ReleaseReplayTest(ControlsCase):
    def flag(self, name):
        from types import SimpleNamespace
        from time import time

        from fleet.store import LeaseSession
        from tests.cli.controls_support import SOL

        session = LeaseSession(name, "pane-" + name, "mac", "acct-codex", SOL, "normal")
        lease = SimpleNamespace(issue=7, role="coder", session=session)
        key = self.accounts.reservations(seats.predecessor, self.database, lease, name, time())
        self.assertTrue(self.accounts.reservations(seats.flag_replacement, key, "unconfirmed"))
        return session

    def test_retry_only_acknowledges_the_original_reservations(self):
        self.flag("first")
        with patch("fleet.cli.release.write_card", side_effect=OSError("lost reply")):
            self.assertNotEqual(self.fleet(*test_release.ARGS)[0], 0)
        self.flag("later")
        self.assertEqual(self.fleet(*test_release.ARGS)[0], 0)
        [entry] = self.accounts.reservations(seats.uncertain_launches, self.database)
        self.assertEqual(entry["request"], "later")

    def test_new_claim_aborts_acknowledgment_on_retry(self):
        self.flag("first")
        with patch("fleet.cli.release.write_card", side_effect=OSError("lost reply")):
            self.assertNotEqual(self.fleet(*test_release.ARGS)[0], 0)
        with open_project(self.database) as store:
            store.open_lease(7, "coder", repository=REPO, stage="Coding", session=self.flag("later"))
        with patch("fleet.cli.release.write_card", return_value=True):
            self.assertEqual(self.fleet(*test_release.ARGS)[0], 0)
        entries = self.accounts.reservations(seats.uncertain_launches, self.database)
        self.assertEqual({entry["request"] for entry in entries}, {"first", "later"})
