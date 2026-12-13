from time import time
from unittest.mock import patch

from fleet.loop.run.actions import AccountHeld
from fleet.loop.run.custody import reconcile, worker_start_key
from fleet.orca import OrcaError
from fleet.orca.adapter import retry_id
from fleet.store import seats

from .support import MACHINE, ROUTE
from .test_custody import CustodyCase


class StaleReservationsTest(CustodyCase):
    def reserve(self, age, dispatch=None):
        def save(connection):
            connection.execute("""INSERT INTO seat_reservations
                (request, agent, account, route, dispatch, terminal, host, reserved_at)
                VALUES ('orphan', 'codex', 'acct-mac', ?, ?, ?, 'mac', ?)""",
                               (ROUTE, dispatch, "term_old" if dispatch else None, time() - age))

        self.accounts.reservations(save)

    def test_admission_expires_only_old_unissued_reservations(self):
        self.reserve(60)
        with self.assertRaisesRegex(AccountHeld, "no free sessions"):
            self.launch(1)
        self.accounts.reservations(lambda db: db.execute(
            "UPDATE seat_reservations SET reserved_at = ? WHERE request = 'orphan'", (time() - 901,)))
        self.launch(1)
        self.assertIsNotNone(self.accounts.reservations(lambda db: db.execute(
            "SELECT settled_at FROM seat_reservations WHERE request = 'orphan'").fetchone()[0]))

    def test_incomplete_launch_needs_covered_absence_even_after_expiry(self):
        self.reserve(3600, "launch-old")
        listing = {"terminals": [], "hostScope": {"hostIds": ["local"]}}
        with patch.object(self.orca, "call", return_value=listing | {"truncated": True}):
            self.assertEqual(reconcile(self.orcas, self.accounts, MACHINE["accounts"]), [])
        with self.assertRaisesRegex(AccountHeld, "no free sessions"):
            self.launch(1)
        with patch.object(self.orca, "call", return_value=listing):
            self.assertEqual(reconcile(self.orcas, self.accounts, MACHINE["accounts"]), ["launch-old"])
        self.launch(1)

    def test_lost_reply_needs_proof_the_worker_never_started(self):
        def lost(**fields):
            fields["before_start"]()
            raise OrcaError("lost reply")

        with patch.object(self.orca, "start_worker", lost), self.assertRaisesRegex(OrcaError, "lost reply"):
            self.launch(1)
        key = worker_start_key("fleet:1")
        self.accounts.reservations(lambda db: db.execute(
            "UPDATE seat_reservations SET reserved_at = ? WHERE request = ?", (time() - 3600, key)))
        reconcile(self.orcas, self.accounts, MACHINE["accounts"])
        with self.assertRaisesRegex(AccountHeld, "no free sessions"):
            self.launch(2)
        self.orca.request_receipts[None, retry_id("fleet:1")] = {
            "state": "completed", "method": "orchestration.workerStart", "receipt": {"state": "failed"}}
        reconcile(self.orcas, self.accounts, MACHINE["accounts"])
        self.launch(2)
        with self.assertRaisesRegex(AccountHeld, "no free sessions"):
            self.launch(1)

    def test_recovered_dispatch_needs_exit_proof_before_releasing_the_seat(self):
        start = self.orca.start_worker

        def lost(**fields):
            start(**fields)
            raise OrcaError("lost reply")

        with patch.object(self.orca, "start_worker", lost), self.assertRaisesRegex(OrcaError, "lost reply"):
            self.launch(1)
        self.accounts.reservations(lambda db: db.execute("UPDATE seat_reservations SET reserved_at = 1"))
        [worker] = self.orca.workers
        dispatch, terminal = worker["dispatchId"], worker["terminal"]
        self.orca.request_receipts[None, retry_id("fleet:1")] = {
            "state": "completed", "method": "orchestration.workerStart",
            "receipt": {"dispatchId": dispatch, "effects": [{"kind": "terminal", "role": "agent", "id": terminal}]}}
        self.orca.harness[dispatch] = {"worker": {"agentTerminalHandle": terminal, "state": "ready"}}
        self.assertEqual(reconcile(self.orcas, self.accounts, MACHINE["accounts"]), [])
        with self.assertRaisesRegex(AccountHeld, "no free sessions"):
            self.launch(2)
        self.orca.harness[dispatch]["worker"]["state"] = "stopped"
        self.assertEqual(reconcile(self.orcas, self.accounts, MACHINE["accounts"]), [dispatch])
        self.launch(2)
