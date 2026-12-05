import threading
import time
import unittest

from fleet.loop.run import Loop
from fleet.loop.run.actions import Seat, claim_text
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

    def test_a_remote_seat_starts_on_its_host_with_an_api_heartbeat(self):
        self.loop.machine = MACHINE | {"limits": {"acct-mac": {"sessions": 0}}}
        self.tracking.url = "https://tracking.example"
        [start] = self.check()["actions"]
        self.assertEqual(start["state"], "started")
        self.assertEqual(self.orcas["mac"].workers, [])
        [lease] = self.leases()
        self.assertEqual(lease.session.host, "pc")
        [fields] = [fields for name, fields in self.orcas["pc"].calls if name == "start_worker"]
        self.assertEqual(fields["worktree"], "/checkouts/pc-worktrees/task/a")
        self.assertIn("FLEET_API_URL=https://tracking.example", fields["brief"])
        self.assertNotIn("FLEET_DB=", fields["brief"])
        self.assertNotIn(str(self.dir), fields["brief"])

    def test_a_dead_remote_coder_restarts_on_the_same_host(self):
        self.tracking.url = "https://tracking.example"
        self.open_lease(host="pc", age=16 * 60)
        [restart] = [action for action in self.check()["actions"] if action["kind"] == "restart"]
        self.assertEqual(restart["state"], "started")
        self.assertEqual(self.orcas["mac"].workers, [])
        [lease] = self.leases()
        self.assertEqual((lease.session.host, lease.restarts), ("pc", 1))

    def test_an_unreachable_claimed_host_waits_even_when_a_local_seat_is_free(self):
        self.tracking.url = "https://tracking.example"
        claim = claim_text(Seat("pc", "acct-pc", ROUTE, "normal", "existing"))
        self.tracking.rows[0]["card"]["agent"] = {"text": claim}
        self.orcas["pc"].down = True
        self.check()
        result = self.check()
        self.assertEqual(result["hosts_down"], ["pc"])
        self.assertIn("host down", result["actions"][0]["state"])
        self.assertEqual(self.tracking.rows[0]["card"]["agent"]["text"], claim)
        self.assertEqual((self.orcas["mac"].workers, self.orcas["pc"].workers, self.leases()), ([], [], []))

    def test_a_dead_remote_coder_waits_if_its_host_is_down(self):
        self.tracking.url = "https://tracking.example"
        self.open_lease(host="pc", age=16 * 60)
        self.orcas["pc"].down = True
        self.check()
        [restart] = [action for action in self.check()["actions"] if action["kind"] == "restart"]
        self.assertIn("host down", restart["state"])
        self.assertEqual((self.orcas["mac"].workers, self.orcas["pc"].workers), ([], []))


if __name__ == "__main__":
    unittest.main()
