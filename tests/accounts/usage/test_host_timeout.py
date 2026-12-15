from datetime import UTC, datetime
from time import time
from unittest.mock import Mock, patch

from fleet.accounts.usage import check_accounts
from fleet.config.machine import load_machine
from fleet.store.accounts import UsageReading
from fleet.tracking.api import Tracking
from tests.cli.controls_support import ControlsCase, SOL


class HostTimeoutTest(ControlsCase):
    def test_start_can_use_a_fresh_account_when_the_probe_times_out(self):
        probe = Mock(side_effect=TimeoutError("timed out"))

        def refresh(store, machine):
            check_accounts(store, machine, read_host=probe)

        with patch("fleet.cli.start.check_accounts", refresh):
            code, _, error = self.fleet("start", "7", "--route", SOL)
        probe.assert_called_once_with("mac")
        self.assertEqual(code, 0, error)
        self.assertEqual(self.leases()[0].session.route, SOL)

    def test_start_and_roadmap_report_the_last_successful_probe_when_usage_expires(self):
        at = int(time()) + 10
        machine = load_machine()
        reading = UsageReading(at - 5, ())
        check_accounts(self.accounts, machine, now=at, read_host=lambda host: {
            ("codex", "provider-id"): reading, ("claude", "acct-claude"): reading})

        def timeout(host):
            raise TimeoutError()

        def refresh(store, machine):
            check_accounts(store, machine, now=at + 600, read_host=timeout)

        tracking = Tracking({}, None, accounts_database=self.accounts.path)
        with patch("fleet.cli.start.check_accounts", refresh), patch("fleet.cli.start.time", return_value=at + 600), \
                patch("fleet.store.accounts.time", return_value=at + 600):
            code, _, error = self.fleet("start", "7", "--route", SOL)
            rows = tracking.check_state("accounts")["usage"]
        stamp = datetime.fromtimestamp(at, UTC).strftime("%Y-%m-%d %H:%M:%S UTC")
        reason = f"host probe timed out (last good probe: {stamp})"
        self.assertEqual(code, 75, error)
        self.assertIn(reason, error)
        self.assertEqual([row["reason"] for row in rows], [reason, reason])
        self.assertFalse(any(row["available"] for row in rows))
