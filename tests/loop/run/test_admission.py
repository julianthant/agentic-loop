from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Thread
from time import time
from unittest.mock import patch

from fleet.cli.review import start_reviewer
from fleet.loop.decide import Action
from fleet.loop.run import actions
from fleet.loop.run.actions import AccountHeld, Seat, claim_text, worker_start_key
from fleet.loop.run.inputs import read_ticket
from fleet.loop.run.restart import restart
from fleet.orca.adapter import OrcaError
from fleet.orca.fake import FakeOrca
from fleet.store import open_project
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
        self.requests = []

    def start_worker(self, **fields):
        self.requests.append(fields["request"])
        self.change()
        return super().start_worker(**fields)


class ClaimAdmissionTest(LoopCase):
    def claim(self):
        seat = Seat("mac", "acct-mac", ROUTE, "normal", "abc123")
        self.tracking.rows[0]["card"]["agent"] = {"text": claim_text(seat)}

    def cap_at_one(self):
        self.loop.machine = MACHINE | {"limits": {"acct-mac": {"sessions": 1}}}
        self.tracking.rows.append(row(2, status="In Progress"))
        self.open_lease(age=60, issue=2)

    def add_spare(self, used=0):
        now = self.clock.now
        self.accounts.record_pass({MAC: UsageReading(now, (UsageWindow("session", used, now + 600),)),
                                   MAC_2: UsageReading(now, ())}, now=now)

    def hold_pending(self, *keys):
        self.loop.machine = MACHINE | {"limits": {key.account: {"sessions": 1} for key in keys}}
        self.accounts.reservations(lambda db: db.executemany("""
            INSERT INTO seat_reservations (request, agent, account, route, reserved_at)
            VALUES (?, 'codex', ?, ?, ?)""", [(key.account, key.account, ROUTE, time()) for key in keys]))

    def test_admission_retries_a_full_claim_on_the_same_route_in_one_start(self):
        self.claim()
        self.add_spare()
        self.hold_pending(MAC)
        self.check()
        [lease] = self.leases()
        [worker] = self.orcas["mac"].workers
        self.assertEqual((lease.session.account, lease.session.route), (MAC_2.account, ROUTE))
        self.assertEqual((worker["account"], worker["dispatchId"]), (MAC_2.account, lease.session.dispatch))
        self.assertEqual([call["account"] for name, call in self.orcas["mac"].calls if name == "start_worker"],
                         [MAC.account, MAC_2.account])

    def test_each_full_account_is_tried_once_and_the_claim_is_cleared(self):
        self.claim()
        self.add_spare()
        self.hold_pending(MAC, MAC_2)
        self.check()
        self.assertEqual([call["account"] for name, call in self.orcas["mac"].calls if name == "start_worker"],
                         [MAC.account, MAC_2.account])
        self.assertEqual((self.leases(), self.orcas["mac"].workers), ([], []))
        self.assertIsNone(self.tracking.rows[0]["card"]["agent"])

    def test_a_lost_fallback_reply_replays_the_spare_claim(self):
        self.claim()
        self.add_spare()
        self.hold_pending(MAC)
        orca = self.loop.orcas["mac"] = self.orcas["mac"] = CrashAfterStart()
        self.check()
        [worker] = orca.workers
        self.assertEqual(self.leases(), [])
        claim = self.tracking.rows[0]["card"]["agent"]["text"]
        self.assertEqual(claim, claim_text(Seat("mac", MAC_2.account, ROUTE, "normal", "abc123")))
        self.clock.now += 61
        self.check()
        [lease] = self.leases()
        self.assertEqual((lease.session.account, lease.session.dispatch), (MAC_2.account, worker["dispatchId"]))
        self.assertEqual(orca.workers, [worker])

    def test_a_lost_replacement_claim_reply_retries_the_new_claim_once(self):
        self.claim()
        self.add_spare()
        self.accounts.record_quota_hold(MAC, now=self.clock.now, resets_at=self.clock.now + 600)
        write = self.tracking.write_card

        def lose_reply(repo, issue, field, value):
            write(repo, issue, field, value)
            if field == "agent" and value.startswith("claim "):
                raise TimeoutError("lost card reply")

        with patch.object(self.tracking, "write_card", lose_reply):
            self.check()
        claim = self.tracking.rows[0]["card"]["agent"]["text"]
        token = actions.read_claim(claim)[0]
        self.assertNotEqual(token, "abc123")
        self.assertEqual(claim, claim_text(Seat("mac", MAC_2.account, ROUTE, "normal", token)))
        self.assertEqual(self.orcas["mac"].workers, [])
        self.clock.now += 61
        self.check()
        self.check()
        [worker] = self.orcas["mac"].workers
        [lease] = self.leases()
        self.assertEqual((lease.session.account, lease.session.dispatch), (MAC_2.account, worker["dispatchId"]))
        self.assertEqual(list(self.orcas["mac"].starts), [f"fleet:{self.project.repository}#1:coder:claim-{token}"])

    def test_a_one_session_threshold_requeues_the_unreserved_claim(self):
        self.claim()
        self.add_spare(95)
        self.loop.machine = MACHINE | {"limits": {MAC.account: {"one_session": {"session": 85}}}}
        self.tracking.rows.append(row(2, status="In Progress"))
        self.open_lease(age=60, issue=2)
        self.check()
        [worker] = self.orcas["mac"].workers
        self.assertEqual(worker["account"], MAC_2.account)

    def test_an_unknown_launch_waits_out_quota_then_replays_the_same_worker(self):
        self.claim()
        self.add_spare()
        orca = self.loop.orcas["mac"] = self.orcas["mac"] = CrashAfterStart()
        self.check()
        [worker] = orca.workers
        self.accounts.record_quota_hold(MAC, now=self.clock.now, resets_at=self.clock.now + 120)
        self.clock.now += 61
        states = [action["state"] for action in self.check()["actions"]]
        self.assertIn(f"waiting: the claimed seat: {ROUTE}: quota hold", states)
        self.assertEqual(self.leases(), [])
        self.assertEqual(orca.workers, [worker])
        self.clock.now += 61
        self.check()
        [lease] = self.leases()
        self.assertEqual(lease.session.dispatch, worker["dispatchId"])
        self.assertEqual(orca.workers, [worker])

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
        self.assertEqual([fields for name, fields in orca.calls if name == "start_worker"], [])
        [request] = orca.requests
        self.assertIsNone(self.accounts.check_state(worker_start_key(request))["result"])
        self.assertEqual(self.leases(), [])

    def test_usage_that_turns_stale_after_the_pick_starts_nothing(self):
        self.starts_nothing_after(lambda: self.accounts.record_pass({MAC: None}, now=time()))

    def test_usage_that_goes_missing_after_the_pick_starts_nothing(self):
        self.starts_nothing_after(lambda: self.accounts.record_pass({}, now=time()))

    def test_a_usage_failure_after_the_pick_starts_nothing(self):
        self.starts_nothing_after(lambda: self.accounts.record_pass({MAC: UsageFailure("network")}, now=time()))


class CrossHostClaimTest(LoopCase):
    hosts = ("mac", "pc")

    def test_an_exhausted_claim_can_start_on_another_tier_host(self):
        now = self.clock.now
        self.accounts.record_pass({MAC: UsageReading(now, (UsageWindow("session", 100, now + 600),)),
                                   AccountKey("pc", "codex", "acct-pc"): UsageReading(now, ())}, now=now)
        seat = Seat("mac", MAC.account, ROUTE, "normal", "abc123")
        self.tracking.rows[0]["card"]["agent"] = {"text": claim_text(seat)}
        self.check()
        [lease] = self.leases()
        self.assertEqual((lease.session.host, lease.session.account), ("pc", "acct-pc"))
        self.assertEqual(self.orcas["mac"].workers, [])


class SeatRaceTest(LoopCase):
    def launch(self, issue, *, orca=None, launch=actions.launch_worker):
        machine = MACHINE | {"limits": {"acct-mac": {"sessions": 1}}}
        return launch(
            orca or self.orcas["mac"], self.accounts, machine, Seat("mac", "acct-mac", ROUTE, "normal"),
            run="run_fleet", worktree="/w", brief="b", title=f"#{issue}", request=f"fleet:{issue}",
            occupant=(str(self.project.database), issue, "coder"),
        )

    def test_a_replacement_receipt_keeps_its_seat_while_the_predecessor_holds_the_lease(self):
        self.tracking.rows = []
        self.check()
        self.tracking.rows = [row(2, status="In Progress")]
        self.open_lease(age=60, issue=2, account="acct-mac-2")
        [predecessor] = self.leases()
        action = Action("restart", 2, "coder", 1, "normal")
        _, info = read_ticket(self.tracking.rows[0], MACHINE["tiers"])
        machine = MACHINE | {"limits": {"acct-mac": {"sessions": 1}}}
        at_transfer, contender_done = Barrier(2), Barrier(2)
        with open_project(self.project.database) as store:
            store_type = type(store)
        transfer = store_type.restart_session

        def pause_transfer(store, *args, **kwargs):
            at_transfer.wait(5)
            contender_done.wait(5)
            return transfer(store, *args, **kwargs)

        with ThreadPoolExecutor() as pool, patch.object(store_type, "restart_session", pause_transfer):
            replacement = pool.submit(restart, self.orcas["mac"], None, self.accounts, self.project, info,
                                      Seat("mac", "acct-mac", ROUTE, "normal"), action, predecessor,
                                      tracking=self.tracking, run="run_fleet", machine=machine)
            at_transfer.wait(5)
            try:
                with self.assertRaisesRegex(AccountHeld, "no free sessions"):
                    self.launch(3)
            finally:
                contender_done.wait(5)
                successor = replacement.result(timeout=5)
        self.assertEqual(self.leases()[0].session, successor)
        with self.assertRaisesRegex(AccountHeld, "no free sessions"):
            self.launch(3)

    def test_an_uncertain_start_stays_reserved_after_fifteen_minutes_and_replays(self):
        self.tracking.rows = []
        self.check()
        orca = self.orcas["mac"]
        start = orca.start_worker

        def lose_receipt(**kwargs):
            start(**kwargs)
            raise OrcaError("lost response")

        with patch.object(orca, "start_worker", lose_receipt), self.assertRaisesRegex(OrcaError, "lost response"):
            self.launch(1)
        later = time() + 16 * 60
        self.accounts.record_pass({MAC: UsageReading(later, ())}, now=later)
        with patch.object(actions, "time", return_value=later):
            try:
                with self.assertRaisesRegex(AccountHeld, "no free sessions"):
                    self.launch(2)
            finally:
                replay = self.launch(1)
                self.assertEqual(replay.dispatch, orca.workers[0]["dispatchId"])
        self.assertEqual(len(orca.workers), 1)

    def test_a_confirmed_reviewer_stop_frees_exactly_one_retry_seat(self):
        self.confirm_reviewer_stop([True])

    def test_a_closed_lease_frees_a_seat_even_if_no_admission_saw_it_live(self):
        self.tracking.rows = []
        self.check()
        orca = self.orcas["mac"]
        session = self.launch(1)
        with open_project(self.project.database) as store:
            store.open_lease(1, "coder", repository=self.project.repository, stage="Coding", session=session)
            orca.stop_worker(session.dispatch, terminal=session.terminal)
            store.delete_lease(1, "coder")
        self.assertNotEqual(self.launch(2).dispatch, session.dispatch)

    def test_request_mismatch_with_a_confirmed_stop_frees_exactly_one_retry_seat(self):
        self.confirm_reviewer_stop([False, True])

    def confirm_reviewer_stop(self, proofs):
        self.tracking.rows = []
        self.check()
        orca = self.orcas["mac"]
        original = self.launch(1)
        orca.stop_worker(original.dispatch, terminal=original.terminal)
        if len(proofs) > 1:
            orca.fail_next("start_worker", code="request_mismatch", request="issued")
        with patch("fleet.cli.review.settled_worker_start", side_effect=proofs):
            replacement = self.launch(1, launch=start_reviewer)
        self.assertNotEqual(replacement.dispatch, original.dispatch)
        with self.assertRaisesRegex(AccountHeld, "no free sessions"):
            self.launch(2)
        self.assertEqual([worker["state"] for worker in orca.workers], ["stopped", "ready"])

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
