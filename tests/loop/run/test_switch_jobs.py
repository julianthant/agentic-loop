from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import patch

from fleet.loop.run import actions
from fleet.loop.run.custody import replacement_lock
from fleet.orca.adapter import OrcaError
from fleet.store.accounts import AccountKey, UsageReading, UsageWindow

from .support import MACHINE, REPO, ROUTE, LoopCase, row


class SwitchJobsTest(LoopCase):
    def setUp(self):
        super().setUp()
        self.tracking.rows = [row(1, status="In Progress")]
        self.open_lease(age=60)
        self.orca = self.orcas["mac"]
        self.usage({"acct-mac": 100, "acct-mac-2": 0})

    def usage(self, rates):
        now = self.clock.now
        self.accounts.record_pass({
            AccountKey("mac", "codex", name): UsageReading(now, (UsageWindow("session", rate, now + 3600),))
            for name, rate in rates.items()
        }, now=now)

    def test_a_stalled_switch_does_not_hold_the_check_or_another_ticket(self):
        self.tracking.rows.append(row(2, body="Tier: normal\nKind: backend\nBranch: `task/b`"))
        self.usage({"acct-mac": 100, "acct-mac-2": 0, "acct-spare": 50})
        self.loop.machine = MACHINE | {"limits": {"acct-mac-2": {"sessions": 1}}}
        entered, release, dispatched = Event(), Event(), Event()
        start = self.orca.start_worker

        def launch(**fields):
            if fields["title"].startswith("#1 "):
                entered.set()
                if not release.wait(10):
                    raise AssertionError("the stalled switch was never released")
            result = start(**fields)
            if fields["title"].startswith("#2 "):
                dispatched.set()
            return result

        self.orca.start_worker = launch
        with ThreadPoolExecutor(max_workers=1) as executor:
            check = executor.submit(self.loop.check)
            try:
                self.assertTrue(entered.wait(5))
                records = {record["issue"]: record["state"] for record in check.result(timeout=5)["actions"]}
                self.assertEqual(records, {1: "queued", 2: "started"})
                self.assertTrue(dispatched.wait(5))
                self.assertEqual(self.leases()[0].session.dispatch, "ctx_old_1")
                self.assertIsNone(self.accounts.check_state(f"switch:{REPO}#1")["result"])
            finally:
                release.set()
        self.jobs.wait(5)

        [record] = [record for record in self.loop.check()["actions"] if record["kind"] == "switch"]
        self.assertTrue(record["state"].endswith(", to acct-mac-2"), record)
        self.assertTrue(record["state"].startswith("started: "), record)
        successor = self.leases()[0].session
        self.assertEqual((successor.account, successor.route), ("acct-mac-2", ROUTE))
        self.assertNotEqual(successor.terminal, "term_old_1")

    def test_a_switch_waits_for_a_briefly_held_replacement_lock(self):
        with replacement_lock(self.project.database, 1, "coder"):
            self.loop.check()
            self.jobs.wait(0.5)
        self.jobs.wait(5)

        self.assertEqual(self.leases()[0].session.account, "acct-mac-2")

    def test_ambiguous_launch_replays_the_saved_seat_when_usage_changes(self):
        progress = self.dir / "roadmap" / "tickets" / "1" / "progress.md"
        progress.parent.mkdir(parents=True)
        start = self.orca.start_worker

        def lost_receipt(**fields):
            start(**fields)
            raise OrcaError("lost launch receipt")

        self.orca.start_worker = lost_receipt
        self.check()
        self.assertEqual(self.leases()[0].session.dispatch, "ctx_old_1")
        self.clock.now += 61
        self.usage({"acct-mac": 100, "acct-mac-2": 100, "acct-spare": 0})
        self.orca.start_worker = start
        self.check()

        self.assertEqual(len(self.orca.workers), 1)
        self.assertEqual(self.leases()[0].session.account, "acct-mac-2")
        switched = self.accounts.check_state(f"switch:{REPO}#1")["result"]
        self.assertEqual((switched["to"], switched["route"]), ("acct-mac-2", ROUTE))
        self.assertIn("Account switch: acct-mac -> acct-mac-2", progress.read_text(encoding="utf-8"))

        # The now-limited successor can queue its own switch in this check.
        [record] = [record for record in self.loop.check()["actions"]
                    if record["kind"] == "switch" and record["attempt"] == 1]
        self.assertTrue(record["state"].startswith("started: "), record)
        self.assertTrue(record["state"].endswith(", to acct-mac-2"), record)

    def test_a_confirmed_refusal_releases_capacity_for_the_next_switch_in_the_check(self):
        self.tracking.rows.append(row(2, status="In Progress", body="Tier: normal\nKind: backend\nBranch: `task/b`"))
        self.open_lease(age=60, issue=2)
        self.loop.machine = MACHINE | {"limits": {"acct-mac-2": {"sessions": 1}}}
        start = self.orca.start_worker
        reason = actions.switch_reason

        def launch(**fields):
            if fields["title"].startswith("#1 "):
                error = OrcaError("refused launch")
                error.refused = True
                raise error
            return start(**fields)

        def switch_reason(orca, accounts, lease, *args, **kwargs):
            if lease.issue == 2:
                self.jobs.wait(5)
            return reason(orca, accounts, lease, *args, **kwargs)

        self.orca.start_worker = launch
        with patch.object(actions, "switch_reason", switch_reason):
            self.check()
        self.assertEqual({lease.issue: lease.session.account for lease in self.leases()},
                         {1: "acct-mac", 2: "acct-mac-2"})
        records = {record["issue"]: record["state"] for record in self.loop.check()["actions"]
                   if record["kind"] == "switch" and not record["state"].startswith("waiting")}
        self.assertEqual(records[1], "failed: OrcaError: refused launch")
        self.assertTrue(records[2].startswith("started: "), records)

    def test_unconfirmed_predecessor_exit_is_reported_after_a_committed_switch(self):
        with patch("fleet.loop.run.restart.stop_confirmed", return_value=False):
            self.check()

        records = {record["kind"]: record["state"] for record in self.loop.check()["actions"]}
        self.assertTrue(records["switch"].startswith("started: "), records)
        self.assertEqual(records["switch cleanup"], "failed: predecessor exit could not be confirmed")
        self.assertEqual(self.leases()[0].session.account, "acct-mac-2")
