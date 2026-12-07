from collections import Counter
from threading import Barrier, Thread
from time import time
from unittest.mock import patch

from fleet.loop.run import actions
from fleet.loop.run.actions import AccountHeld, Seat, claim_text, worker_start_key
from fleet.orca.fake import FakeOrca
from fleet.store.accounts import AccountKey, AccountsStore, UsageFailure, UsageReading, UsageWindow

from .support import MACHINE, ROUTE, LoopCase, row
from .test_run import CrashAfterStart

MAC = AccountKey("mac", "codex", "acct-mac")
MAC_2 = AccountKey("mac", "codex", "acct-mac-2")


class TurnsUnreachable(FakeOrca):
    def __init__(self, accounts, clock, change=None):
        super().__init__()
        self.accounts, self.clock = accounts, clock
        self.change = change or (lambda: self.accounts.record_unreachable(MAC, at=self.clock.now + 1))

    def ensure_worktree(self, **fields):
        self.change()
        return super().ensure_worktree(**fields)


class ClaimAdmissionTest(LoopCase):
    def claim(self):
        seat = Seat("mac", "acct-mac", ROUTE, "normal", "abc123")
        self.tracking.rows[0]["card"]["agent"] = {"text": claim_text(seat)}

    def cap_at_one(self):
        self.loop.machine = MACHINE | {"limits": {"acct-mac": {"sessions": 1}}}
        self.tracking.rows.append(row(2, status="In Progress"))
        self.open_lease(age=60, issue=2)

    def test_an_unreserved_claim_on_a_full_account_waits_instead_of_starting(self):
        self.claim()
        self.cap_at_one()
        [start] = [action for action in self.check()["actions"] if action["issue"] == 1]
        self.assertIn("waiting: the claimed seat", start["state"])
        self.assertIn("no free sessions", start["state"])
        self.assertEqual(self.orcas["mac"].workers, [])

    def test_an_unreserved_claim_on_an_unreachable_account_waits(self):
        self.claim()
        self.accounts.record_unreachable(MAC, at=self.clock.now + 1)
        [start] = self.check()["actions"]
        self.assertIn("waiting: the claimed seat", start["state"])
        self.assertIn("unreachable", start["state"])
        self.assertEqual(self.orcas["mac"].workers, [])

    def test_a_reserved_claim_replays_even_when_the_account_filled_since(self):
        orca = self.loop.orcas["mac"] = self.orcas["mac"] = CrashAfterStart()
        self.check()
        self.assertEqual((len(orca.workers), self.leases()), (1, []))
        self.cap_at_one()
        self.clock.now += 61
        self.check()
        self.assertEqual(len(orca.workers), 1)
        self.assertIn(1, [lease.issue for lease in self.leases()])

    def test_a_new_reservation_refuses_an_account_that_turned_unreachable_after_the_pick(self):
        self.loop.orcas["mac"] = self.orcas["mac"] = orca = TurnsUnreachable(self.accounts, self.clock)
        self.check()
        self.assertEqual(orca.workers, [])
        self.assertEqual(self.leases(), [])
        self.assertIsNone(self.tracking.rows[0]["card"]["agent"])


    def starts_nothing_after(self, change):
        orca = self.loop.orcas["mac"] = self.orcas["mac"] = TurnsUnreachable(self.accounts, self.clock, change)
        self.check()
        self.assertEqual(orca.workers, [])
        [call] = [fields for name, fields in orca.calls if name == "start_worker"]
        self.assertIsNone(self.accounts.check_state(worker_start_key(call["request"]))["result"])
        self.assertEqual(self.leases(), [])

    def test_usage_that_turns_stale_after_the_pick_starts_nothing(self):
        self.starts_nothing_after(lambda: self.accounts.record_pass({MAC: None}, now=time()))

    def test_usage_that_goes_missing_after_the_pick_starts_nothing(self):
        self.starts_nothing_after(lambda: self.accounts.record_pass({}, now=time()))

    def test_a_usage_failure_after_the_pick_starts_nothing(self):
        self.starts_nothing_after(lambda: self.accounts.record_pass({MAC: UsageFailure("network")}, now=time()))


class SeatRaceTest(LoopCase):
    def test_two_concurrent_starts_for_the_last_seat_admit_one_and_the_other_waits(self):
        machine = MACHINE | {"limits": {"acct-mac": {"sessions": 1}}}
        barrier = Barrier(2)
        admit = AccountsStore.admit

        def together(*args, **kwargs):
            barrier.wait(5)
            return admit(*args, **kwargs)

        outcomes = {}

        def start(issue):
            orca = FakeOrca()
            try:
                actions.launch_worker(orca, self.accounts, machine, Seat("mac", "acct-mac", ROUTE, "normal"),
                                      run="run_fleet", worktree="/w", brief="b", title=f"#{issue}",
                                      request=f"fleet:{issue}", occupant=(str(self.project.database), issue, "coder"))
                outcomes[issue] = "started"
            except AccountHeld as error:
                outcomes[issue] = str(error)

        with patch.object(AccountsStore, "admit", together):
            threads = [Thread(target=start, args=(issue,)) for issue in (1, 2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(10)
        self.assertEqual(sorted(outcomes.values()), ["no free sessions", "started"])


class RestartSpreadTest(LoopCase):
    def test_a_batch_of_restarts_reaches_every_eligible_account_weighted_by_usage_left(self):
        self.loop.machine = MACHINE | {"limits": {"acct-mac": {"sessions": 10}, "acct-mac-2": {"sessions": 10}}}
        seen = time()
        self.accounts.record_pass({MAC: UsageReading(seen, (UsageWindow("session", 0, None),)),
                                   MAC_2: UsageReading(seen, (UsageWindow("session", 90, None),))}, now=self.clock.now)
        self.tracking.rows = [row(issue, status="In Progress") for issue in range(1, 8)]
        for issue in range(1, 7):
            self.open_lease(age=16 * 60, issue=issue)
        self.open_lease(age=60, issue=7, account="acct-mac-2")
        restarts = [action for action in self.check()["actions"] if action["kind"] == "restart"]
        self.assertEqual(len(restarts), 6)
        started = [fields["account"] for name, fields in self.orcas["mac"].calls if name == "start_worker"]
        self.assertEqual(len(started), 6)
        self.assertEqual(Counter(started), {"acct-mac": 5, "acct-mac-2": 1})
