from time import time

from fleet.loop.run import actions
from fleet.loop.run.actions import AccountHeld, Seat, screen_stop, worker_start_key
from fleet.orca.adapter import OrcaError
from fleet.orca.fake import FakeOrca
from fleet.store.accounts import UNREACHABLE, UsageReading

from .support import MACHINE, ROUTE, LoopCase
from .test_admission import MAC

DISCOVERY = "account/read failed: workspace routing discovery timed out"


class AmbiguousOutage(FakeOrca):
    def start_worker(self, **fields):
        self.record("start_worker", request=fields["request"])
        fields["before_start"]()
        raise OrcaError(f"orchestration worker-start failed (exit 1): {DISCOVERY}", "start_outcome_unknown")


class LaunchOutageTest(LoopCase):
    def launch(self, issue, orca):
        return actions.launch_worker(
            orca, self.accounts, MACHINE | {"limits": {"acct-mac": {"sessions": 1}}},
            Seat("mac", "acct-mac", ROUTE, "normal"), run="run_fleet", worktree="/w", brief="b", title=f"#{issue}",
            request=f"fleet:{issue}", occupant=(str(self.project.database), issue, "coder"),
        )

    def usage(self):
        return {row.key: row for row in self.accounts.list_accounts()}[MAC]

    def test_a_provider_timeout_with_an_unknown_start_outcome_holds_the_account_and_keeps_the_seat(self):
        with self.assertRaises(OrcaError) as raised:
            self.launch(1, AmbiguousOutage())
        self.assertFalse(raised.exception.refused)
        self.assertEqual(self.usage().reason, UNREACHABLE)
        self.assertEqual(getattr(self.usage(), "unreachable_kind", None), "discovery timed out")
        issued = raised.exception.fleet_issued
        self.assertIsNotNone(self.accounts.check_state(worker_start_key(issued))["result"])
        later = time() + 5
        self.accounts.record_pass({MAC: UsageReading(later, ())}, now=later)
        self.assertTrue(self.usage().available, self.usage().reason)
        orca = FakeOrca()
        with self.assertRaises(AccountHeld):
            self.launch(2, orca)
        self.launch(1, orca)
        self.assertEqual([fields["request"] for name, fields in orca.calls if name == "start_worker"][-1], issued)
        self.assertEqual(len(orca.workers), 1)


class ScreenOccurrenceTest(LoopCase):
    def setUp(self):
        super().setUp()
        self.open_lease(age=60)
        [self.lease] = self.leases()
        self.orca = self.orcas["mac"]
        self.start = time()

    def poll(self, offset, *lines):
        self.orca.screens[self.lease.session.terminal] = list(lines)
        return screen_stop(self.orca, self.lease, self.accounts, self.start + offset)

    def recover(self, offset):
        at = self.start + offset
        self.accounts.record_pass({MAC: UsageReading(at, ())}, now=at)

    def usage(self):
        return {row.key: row for row in self.accounts.list_accounts(now=self.start + 200)}[MAC]

    def test_an_error_older_than_a_good_reading_holds_nothing_now_or_on_the_next_poll(self):
        self.recover(105)
        self.assertIsNone(self.poll(100, "working", DISCOVERY))
        self.assertIsNone(self.poll(110, "working", DISCOVERY))
        self.assertTrue(self.usage().available, self.usage().reason)

    def test_an_identical_error_after_recovery_and_a_clean_tail_is_a_new_occurrence(self):
        self.assertEqual(self.poll(100, DISCOVERY), UNREACHABLE)
        self.recover(110)
        self.assertIsNone(self.poll(120, "working"))
        self.assertEqual(self.poll(130, DISCOVERY), UNREACHABLE)
        self.assertEqual(self.usage().reason, UNREACHABLE)

    def test_an_old_error_under_unrelated_output_stays_consumed_after_recovery(self):
        self.assertEqual(self.poll(100, DISCOVERY), UNREACHABLE)
        self.recover(110)
        self.assertIsNone(self.poll(120, DISCOVERY, "unrelated output"))
        self.assertTrue(self.usage().available, self.usage().reason)

    def test_an_unreadable_tail_is_no_boundary_between_occurrences(self):
        self.assertEqual(self.poll(100, DISCOVERY), UNREACHABLE)
        self.recover(110)
        self.orca.down = True
        self.assertIsNone(screen_stop(self.orca, self.lease, self.accounts, self.start + 120))
        self.orca.down = False
        self.assertIsNone(self.poll(130, DISCOVERY))
        self.assertTrue(self.usage().available, self.usage().reason)

    def test_a_late_tail_read_does_not_reset_a_newer_consumed_occurrence(self):
        self.assertEqual(self.poll(100, DISCOVERY), UNREACHABLE)
        self.recover(110)
        self.assertIsNone(self.poll(90, "working"))
        self.assertIsNone(self.poll(130, DISCOVERY))
        self.assertTrue(self.usage().available, self.usage().reason)
