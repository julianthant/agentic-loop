import threading
import time
import unittest

from fleet.loop.run import Loop
from fleet.loop.run.inputs import read_ticket
from fleet.store import open_project
from fleet.store.accounts import AccountKey, UsageReading, UsageWindow

from .support import MACHINE, ROUTE, LoopCase, row
from .test_run import CrashAfterStart, HangingOrca


def workers(orca):
    return len(orca.workers)


class CardTest(LoopCase):
    def test_a_live_lease_whose_card_stayed_in_todo_gets_its_card_written(self):
        self.open_lease(age=60)
        self.check()
        self.assertIn((1, "agent", ROUTE), self.tracking.cards)
        self.assertIn((1, "status", "In Progress"), self.tracking.cards)
        self.assertEqual(self.orcas["mac"].workers, [])


class KeyTest(LoopCase):
    def test_a_ticket_back_in_todo_starts_a_new_worker(self):
        self.check()
        with open_project(self.project.database) as store:
            store.delete_lease(1, "coder")
        self.tracking.rows[0]["card"] = {"status": {"name": "Todo"}}
        self.check()
        self.assertEqual(workers(self.orcas["mac"]), 2)

    def test_a_new_lease_life_restarts_under_a_new_key(self):
        self.open_lease(age=16 * 60)
        self.check()
        with open_project(self.project.database) as store:
            store.delete_lease(1, "coder")
        self.clock.now += 5
        self.open_lease(age=16 * 60)
        self.check()
        self.assertEqual(workers(self.orcas["mac"]), 2)


class SeatTest(LoopCase):
    def two_accounts(self, busy=None):
        self.accounts.record_pass({
            AccountKey("mac", "codex", name): UsageReading(
                time.time(), (UsageWindow("5h", 50, None),) if name == busy else ())
            for name in ("acct-mac", "acct-mac-2")}, now=time.time())

    def test_a_rerun_records_the_seat_the_replayed_worker_runs_on(self):
        self.two_accounts()
        self.loop.orcas["mac"] = CrashAfterStart()
        self.check()
        self.two_accounts(busy="acct-mac")
        self.clock.now += 61
        self.check()
        self.assertEqual([lease.session.account for lease in self.leases()], ["acct-mac"])

    def test_a_seat_taken_by_a_start_in_flight_is_counted(self):
        self.loop.machine = MACHINE | {"limits": {"acct-mac": {"sessions": 1}}}
        orca = self.loop.orcas["mac"] = HangingOrca()
        self.addCleanup(orca.release.set)
        self.loop.check()
        self.tracking.rows.append(row(2, body="Branch: task/b"))
        states = {action["issue"]: action["state"] for action in self.loop.check()["actions"]}
        self.assertTrue(states[2].startswith("waiting: "), states)


class TierTest(unittest.TestCase):
    def test_a_configured_tier_name_anywhere_on_the_line_is_the_tier(self):
        ticket, info = read_ticket(row(body="Tier: backend, hard"), MACHINE["tiers"])
        self.assertEqual((ticket.tier, info.kind), ("hard", "backend"))
        ticket, info = read_ticket(row(body="Tier: UI, normal"), MACHINE["tiers"])
        self.assertEqual((ticket.tier, info.kind), ("normal", "ui"))


class AccountCheckTest(LoopCase):
    def test_a_requested_account_check_runs_before_the_next_loop_check(self):
        loop = Loop([self.project], self.tracking, self.orcas, self.accounts, MACHINE, run="run_fleet", log=self.logs.append)
        stop = threading.Event()
        runner = threading.Thread(target=loop.run, args=(stop,), kwargs={"poll": 0.01})
        runner.start()
        self.addCleanup(runner.join)
        self.addCleanup(stop.set)
        deadline = time.monotonic() + 5
        while self.accounts.check_state("loop")["result"] is None and time.monotonic() < deadline:
            time.sleep(0.01)
        self.accounts.request_check("accounts")
        deadline = time.monotonic() + 3
        while self.accounts.check_state("accounts")["pending"] and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertFalse(self.accounts.check_state("accounts")["pending"])


class RemoteTest(LoopCase):
    hosts = ("mac", "pc")

    def test_a_dead_remote_coder_waits_for_a_decision_instead_of_a_new_local_worktree(self):
        self.open_lease(host="pc", age=16 * 60)
        [restart] = [action for action in self.check()["actions"] if action["kind"] == "restart"]
        self.assertTrue(restart["state"].startswith("needs a decision"), restart)
        self.assertEqual((self.orcas["mac"].workers, self.orcas["pc"].workers), ([], []))


if __name__ == "__main__":
    unittest.main()
