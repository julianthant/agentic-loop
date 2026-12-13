from dataclasses import replace
from time import time
from unittest.mock import patch

from fleet.accounts.pick import pick_from_stores
from fleet.loop.run.actions import AccountHeld
from fleet.loop.run.custody import reconcile
from fleet.store import LeaseSession, open_project, seats
from fleet.store.accounts import AccountKey, UsageReading

from .support import MACHINE, ROUTE
from .test_custody import CAP_ONE, CustodyCase


class DisplacedCase(CustodyCase):
    dispatch = "launch-old"

    def setUp(self):
        super().setUp()
        self.old = LeaseSession(self.dispatch, "term_old", "mac", "acct-mac", ROUTE, "normal")
        successor = replace(self.old, dispatch="ctx_new", terminal="term_new", account="acct-mac-2")
        with open_project(self.project.database) as store:
            store.open_lease(1, "coder", repository=self.project.repository, stage="Coding", session=self.old)
            store.replace_session(1, "coder", successor)
        self.listing = {"terminals": [{"handle": "other"}], "hostScope": {"hostIds": ["local"]}}

    def reconcile(self, **changes):
        with patch.object(self.orca, "call", return_value=self.listing | changes):
            return reconcile(self.orcas, self.accounts, MACHINE["accounts"])

    def rows(self):
        with open_project(self.project.database) as store:
            return seats.displaced(store._connection)[1]


class DisplacedWorkerTest(DisplacedCase):
    dispatch = "ctx_old"

    def setUp(self):
        super().setUp()
        self.info = {
            "dispatch": {"id": self.dispatch},
            "worker": {"agentTerminalHandle": self.old.terminal},
            "terminalResource": {"terminalHandle": self.old.terminal, "releaseState": "released"},
            "terminal": None,
        }
        self.orca.harness[self.dispatch] = self.info

    def test_released_worker_with_null_terminal_is_pruned_and_frees_its_seat(self):
        self.assertEqual(self.reconcile(), [self.dispatch])
        self.assertEqual(self.rows(), [])
        self.launch(2)

    def test_live_worker_with_null_terminal_keeps_its_seat(self):
        self.info["terminalResource"]["releaseState"] = "active"
        self.info["projection"] = {"liveness": {"verdict": "live"}}
        self.assertEqual(self.reconcile(), [])
        self.assertEqual(len(self.rows()), 1)
        with self.assertRaisesRegex(AccountHeld, "no free sessions"):
            self.launch(2)

    def test_null_terminal_does_not_excuse_conflicting_or_malformed_identity(self):
        for change in ({"worker": {"agentTerminalHandle": "other"}}, {"dispatch": {"id": "other"}},
                       {"terminal": []}, {"terminal": False}):
            with self.subTest(change=change):
                self.orca.harness[self.dispatch] = self.info | change
                self.assertEqual(self.reconcile(), [])
                self.assertEqual(len(self.rows()), 1)


class DisplacedSeatsTest(DisplacedCase):
    def test_covered_absence_without_launch_custody_releases_and_prunes_once(self):
        with self.assertRaisesRegex(AccountHeld, "no free sessions"):
            self.launch(2)
        self.assertEqual(self.reconcile(), [self.old.dispatch])
        self.assertEqual(self.rows(), [])
        self.assertEqual(self.reconcile(), [])
        self.launch(2)

    def test_listed_or_unconfirmed_terminal_keeps_the_seat(self):
        for changes in ({"terminals": [{"handle": self.old.terminal}]}, {"truncated": True},
                        {"hostScope": {}}, {"terminals": [None]}, {"terminals": [{}]},
                        {"terminals": [{"handle": "new", "dispatchId": self.old.dispatch}]},
                        {"hostScope": {"hostIds": ["local"], "omittedHostIds": ["local"]}},
                        {"hostScope": {"hostIds": ["other"], "omittedHostIds": ["local"]}}):
            with self.subTest(changes=changes):
                self.assertEqual(self.reconcile(**changes), [])
                self.assertEqual(len(self.rows()), 1)
                with self.assertRaisesRegex(AccountHeld, "no free sessions"):
                    self.launch(2)

    def test_listing_is_shared_by_displaced_workers_on_the_same_host(self):
        second = replace(self.old, dispatch="launch-second", terminal="term_second")
        with open_project(self.project.database) as store:
            store.open_lease(3, "coder", repository=self.project.repository, stage="Coding", session=second)
            store.replace_session(3, "coder", replace(second, dispatch="ctx_other", terminal="term_other"))
        with patch.object(self.orca, "call", return_value=self.listing) as listing:
            self.assertCountEqual(reconcile(self.orcas, self.accounts, MACHINE["accounts"]),
                                  [self.old.dispatch, second.dispatch])
        listing.assert_called_once_with("terminal", "list", "--limit", "1000")

    def test_pruning_retries_offline_and_preserves_legacy_question_senders(self):
        with open_project(self.project.database) as store:
            with store._connection as connection:
                connection.execute("DELETE FROM question_seats WHERE dispatch = ?", (self.dispatch,))
                connection.execute("""CREATE TRIGGER refuse_prune BEFORE DELETE ON displaced_seats
                                      BEGIN SELECT RAISE(ABORT, 'blocked'); END""")
        self.assertEqual(self.reconcile(), [self.dispatch])
        self.assertEqual(len(self.rows()), 1)
        with open_project(self.project.database) as store:
            store._connection.execute("DROP TRIGGER refuse_prune")
        reconcile({}, self.accounts, MACHINE["accounts"])
        self.assertEqual(self.rows(), [])
        with open_project(self.project.database) as store:
            self.assertEqual(store.retired_questions({"question": self.old.terminal}), {"question"})

    def test_an_already_recorded_exit_is_pruned_even_when_offline(self):
        self.accounts.reservations(seats.record_exit, self.old.dispatch, time(),
                                   host=self.old.host, terminal=self.old.terminal)
        reconcile({}, self.accounts, MACHINE["accounts"])
        self.assertEqual(self.rows(), [])

    def test_a_known_pane_under_a_new_handle_keeps_the_seat_without_a_worktree(self):
        def save(connection):
            connection.execute("""INSERT INTO seat_reservations
                (request, agent, account, route, dispatch, terminal, host, pane, execution_host, reserved_at, settled_at)
                VALUES ('old', 'codex', ?, ?, ?, ?, ?, 'pane-old', 'local', 1, 2)""",
                               (self.old.account, ROUTE, self.old.dispatch, self.old.terminal, self.old.host))

        self.accounts.reservations(save)
        self.assertEqual(self.reconcile(terminals=[{"handle": "new", "recordedPaneKey": "pane-old"}]), [])
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual(self.reconcile(), [self.old.dispatch])

    def test_picker_skips_the_account_admission_refuses_until_exit(self):
        keys = [AccountKey("mac", "codex", name) for name in ("acct-mac", "acct-mac-2")]
        self.accounts.record_pass({key: UsageReading(time(), ()) for key in keys}, now=time())
        machine = CAP_ONE | {"limits": {"acct-mac": {"sessions": 1}, "acct-mac-2": {"sessions": 2}}}

        def pick():
            with open_project(self.project.database) as store:
                return pick_from_stores("normal", "backend", "coder", machine, self.accounts, [store]).account

        with self.assertRaisesRegex(AccountHeld, "no free sessions"):
            self.launch(2, machine=machine)
        self.assertEqual(pick(), keys[1])
        self.accounts.reservations(seats.record_exit, self.old.dispatch, time(),
                                   host=self.old.host, terminal=self.old.terminal)
        self.assertEqual(pick(), keys[0])
        self.launch(2, machine=machine)
