import time
from unittest.mock import patch

from fleet.store import open_project
from fleet.store.accounts import AccountKey, UsageReading, UsageWindow

from .support import MACHINE, ROUTE, LoopCase, row

FULL = (UsageWindow("session", 100, time.time() + 3600),)


class SwitchTest(LoopCase):
    def usage(self, **windows):
        """Seed what Orca shows now for the two codex accounts on the Mac."""
        self.accounts.record_pass({AccountKey("mac", "codex", name): UsageReading(time.time(), windows.get(name, ()))
                                   for name in ("acct-mac", "acct-mac-2")}, now=time.time())

    def test_a_lease_on_an_account_at_100_percent_restarts_on_another_in_the_same_worktree(self):
        self.tracking.rows = [row(1, status="In Progress")]
        self.usage(**{"acct-mac": FULL})
        self.open_lease(age=60)
        [record] = self.check()["actions"]
        self.assertEqual((record["kind"], record["account"]), ("switch", "acct-mac"))
        [lease] = self.leases()
        self.assertEqual((lease.session.account, lease.restarts), ("acct-mac-2", 1))
        orca = self.orcas["mac"]
        [start] = [call for name, call in orca.calls if name == "start_worker"]
        self.assertEqual(start["worktree"], orca.worktrees["task/a"])
        self.assertIn(("stop_worker", {"dispatch": "ctx_old_1"}), orca.calls)
        switched = self.accounts.check_state("switch:example-org/example-app#1")["result"]
        self.assertEqual((switched["from"], switched["to"]), ("acct-mac", "acct-mac-2"))
        self.assertIn("100%", switched["reason"])

    def test_a_usage_limit_on_the_screen_moves_a_lease_that_orca_still_shows_free(self):
        self.tracking.rows = [row(1, status="In Progress")]
        self.usage()
        self.open_lease(age=60)
        self.orcas["mac"].screens["term_old_1"] = ["You've hit your usage limit."]
        self.check()
        [lease] = self.leases()
        self.assertEqual(lease.session.account, "acct-mac-2")

    def test_a_rate_limited_lease_takes_the_one_free_seat_before_a_new_ticket(self):
        self.tracking.rows = [row(1, status="In Progress"), row(2)]
        self.loop.machine = MACHINE | {"limits": {"acct-mac-2": {"sessions": 1}}}
        self.usage(**{"acct-mac": FULL})
        self.open_lease(age=60)
        records = {record["issue"]: record for record in self.check()["actions"]}
        self.assertEqual(records[1]["kind"], "switch")
        self.assertTrue(records[2]["state"].startswith("waiting"), records[2])
        self.assertEqual([lease.issue for lease in self.leases()], [1])

    def test_a_merging_lease_waits_while_its_pull_request_is_mid_merge(self):
        self.tracking.rows = [row(1, status="In Progress")]
        self.usage(**{"acct-mac": FULL})
        self.open_lease(age=60)
        with patch("fleet.loop.run.actions.pr_mid_merge", return_value=True), \
                patch("fleet.loop.run.actions.limit_stopped", return_value=False):
            with open_project(self.project.database) as store:
                store.set_stage(1, "coder", "Merging", None)
            [record] = self.check()["actions"]
        self.assertEqual(record["state"], "waiting: mid-merge")
        self.assertEqual(self.leases()[0].session.account, "acct-mac")


class JustInTimeTest(LoopCase):
    def test_every_check_reads_usage_once_and_picks_from_that_reading(self):
        def orca_shows_it_full():
            self.reads += 1
            self.accounts.record_pass({AccountKey("mac", "codex", "acct-mac"): UsageReading(time.time(), FULL)},
                                      now=time.time())

        self.loop.read_usage = orca_shows_it_full  # the store still holds an older reading showing it free
        [start] = self.check()["actions"]
        self.assertEqual(self.reads, 1)
        self.assertIn("quota exhausted", start["state"])
        self.assertEqual(self.leases(), [])

    def test_an_account_whose_reading_is_old_is_unavailable_and_names_its_age(self):
        old = time.time() - 40 * 60
        self.accounts.record_pass({AccountKey("mac", "codex", "acct-mac"): UsageReading(old, ())}, now=time.time())
        [start] = self.check()["actions"]
        self.assertIn("usage stale: 40m", start["state"])
        self.assertIn(ROUTE, start["state"])
