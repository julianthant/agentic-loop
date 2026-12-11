from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from fleet.store import LeaseSession, custody, events, open_project


class CustodyStoreTest(TestCase):
    def setUp(self):
        self.database = Path(self.enterContext(TemporaryDirectory())) / "project.sqlite3"
        self.store = self.enterContext(open_project(self.database))
        self.owners = {issue: self.lease(issue) for issue in (1, 2, 3)}

    def lease(self, issue):
        owner = {"dispatch": f"ctx_{issue}", "terminal": f"pane-{issue}"}
        session = LeaseSession(**owner, host="mac", account="", route="agent/model/effort", tier="normal")
        self.store.open_lease(issue, "coder", repository="team/project", stage="Coding", session=session)
        return owner

    def take(self, issue):
        return custody.take(self.store, "window", issue, **self.owners[issue])

    def release(self, issue):
        custody.release(self.store, "window", issue, **self.owners[issue])

    def line(self):
        listed = custody.listing(self.store, "window")
        return listed["holder"] and listed["holder"]["issue"], [row["issue"] for row in listed["queue"]]

    def test_takes_queue_in_arrival_order_and_repeat_safely(self):
        self.assertEqual(self.take(2), {"granted": True, "holder": 2, "position": 0})
        self.assertEqual(self.take(3), {"granted": False, "holder": 2, "position": 1})
        self.assertEqual(self.take(1), {"granted": False, "holder": 2, "position": 2})
        self.assertEqual(self.take(3)["position"], 1)
        self.assertTrue(self.take(2)["granted"])
        self.assertEqual(self.line(), (2, [3, 1]))

    def test_double_release_passes_the_resource_once(self):
        for issue in (1, 2, 3):
            self.take(issue)
        self.release(1)
        self.release(1)
        self.assertEqual(self.line(), (2, [3]))

    def test_release_by_a_non_holder_is_refused(self):
        self.take(1)
        self.take(2)
        for issue in (2, 3):
            with self.subTest(issue=issue), self.assertRaises(custody.NotHolder):
                self.release(issue)
        self.assertEqual(self.line(), (1, [2]))

    def test_ending_a_coder_lease_frees_and_leaves_the_queue(self):
        for issue in (1, 2, 3):
            self.take(issue)
        self.store.delete_lease(2, "coder")
        self.assertEqual(self.line(), (1, [3]))
        self.store.delete_lease(1, "coder")
        self.assertEqual(self.line(), (3, []))

    def restart(self, issue, observation=None):
        old = next(lease for lease in self.store.list_leases() if lease.issue == issue)
        if observation is not None:
            self.store.record_harness(old, {**observation, "observed_at": 1})
        new = replace(old.session, dispatch=f"restarted_{issue}")
        self.assertTrue(self.store.restart_session(old, new))
        self.owners[issue] = {"dispatch": new.dispatch, "terminal": new.terminal}
        return old.session.dispatch

    def test_the_old_exit_receipt_drops_a_restarted_holder_or_waiter(self):
        for observation in (None, {"liveness": "live"}, {"connected": False}):
            for issue, left in ((1, (2, [])), (2, (1, []))):
                with self.subTest(observation=observation, issue=issue):
                    self.setUp()
                    self.take(1)
                    self.take(2)
                    events.confirm_exit(self.database, self.restart(issue, observation), 2)
                    self.assertEqual(self.line(), left)

    def test_a_successor_that_takes_before_the_old_receipt_keeps_its_place(self):
        for issue, granted, position in ((1, True, 0), (2, False, 1)):
            with self.subTest(issue=issue):
                self.setUp()
                self.take(1)
                self.take(2)
                old = self.restart(issue)
                self.assertEqual(self.take(issue), {"granted": granted, "holder": 1, "position": position})
                events.confirm_exit(self.database, old, 2)
                self.assertEqual(self.line(), (1, [2]))

    def test_a_promoted_waiter_is_fresh_after_the_grant_mail_and_a_retold_holder_keeps_the_clock(self):
        self.take(1)
        self.take(2)
        self.release(1)
        now = self.store._clock()
        self.store._clock = lambda: now
        with self.store._transaction():
            self.store._connection.execute(
                "UPDATE custody SET told = 1, since = ? WHERE resource = 'window' AND issue = 2 AND state = 'held'",
                (now,))
        granted = custody.take(self.store, "window", 2, budget=60, **self.owners[2])
        self.assertTrue(granted["fresh"])
        self.assertEqual((granted["elapsed"], granted["left"], granted["over"]), (0, 60, 0))
        with self.store._transaction():
            self.store._connection.execute(
                "UPDATE custody SET since = ? WHERE resource = 'window' AND issue = 2 AND state = 'held'",
                (now - 90,))
        self.restart(2)
        retold = custody.take(self.store, "window", 2, budget=60, **self.owners[2])
        self.assertFalse(retold["fresh"])
        self.assertEqual((retold["holder"], retold["elapsed"], retold["left"], retold["over"]), (2, 1.5, 58.5, 0))

    def test_project_upgrade_replaces_the_liveness_inferring_transfer(self):
        self.take(1)
        with self.store._connection as db:
            db.execute("DROP TRIGGER IF EXISTS carry_handoff_custody")
            db.execute("""CREATE TRIGGER IF NOT EXISTS inherit_live_custody AFTER UPDATE OF dispatch ON leases
                WHEN OLD.role = 'coder' AND OLD.dispatch != NEW.dispatch
                BEGIN UPDATE custody SET dispatch = NEW.dispatch WHERE issue = OLD.issue AND dispatch = OLD.dispatch;
                END""")
        with open_project(self.database):
            pass
        events.confirm_exit(self.database, self.restart(1, {"liveness": "live"}), 2)
        self.assertEqual(self.line(), (None, []))

    def test_a_live_handoff_or_promotion_carries_custody_despite_a_stale_exit_observation(self):
        for promote in (False, True):
            with self.subTest(promote=promote):
                self.take(1)
                self.take(2)
                old = next(lease for lease in self.store.list_leases() if lease.issue == 1)
                self.store.record_harness(old, {"liveness": "exited", "observed_at": 1})
                new = replace(old.session, dispatch=f"successor_{promote}", tier="hard" if promote else "normal")
                if promote:
                    with self.store.owned_lease(1, "coder", **self.owners[1]):
                        self.store.promote_coder(1, new, 1, "promotion", log="handed_off")
                else:
                    self.store.replace_session(1, "coder", new, previously=old.session, log="handed_off")
                self.owners[1] = {"dispatch": new.dispatch, "terminal": new.terminal}
                events.confirm_exit(self.database, old.session.dispatch, 2)
                self.assertEqual(self.line(), (1, [2]))

    def test_project_upgrade_binds_legacy_custody_to_the_current_coder(self):
        self.take(1)
        old = next(lease.session for lease in self.store.list_leases() if lease.issue == 1)
        with self.store._connection as db:
            db.execute("DROP TRIGGER drop_unreserved_exit_custody")
            for trigger in db.execute("SELECT name FROM sqlite_master WHERE type = 'trigger' AND name IN "
                                      "('inherit_live_custody', 'carry_handoff_custody')").fetchall():
                db.execute(f'DROP TRIGGER "{trigger[0]}"')
        new = replace(old, dispatch="successor")
        self.store.replace_session(1, "coder", new, previously=old, log="handed_off")
        with open_project(self.database) as upgraded:
            (pending,) = custody.waiting(upgraded)
            self.assertEqual(pending["dispatch"], new.dispatch)
            events.confirm_exit(self.database, old.dispatch, 2)
            self.assertEqual(custody.listing(upgraded, "window")["holder"]["issue"], 1)

    def test_reorder_moves_named_waiters_first_without_displacing_the_holder(self):
        self.owners[4] = self.lease(4)
        for issue in (1, 2, 3, 4):
            self.take(issue)
        custody.reorder(self.store, "window", [4, 1])
        self.assertEqual(self.line(), (1, [4, 2, 3]))
        self.release(1)
        self.assertEqual(self.line(), (4, [2, 3]))

    def test_reorder_refuses_a_ticket_outside_the_line_and_changes_nothing(self):
        for issue in (1, 2):
            self.take(issue)
        with self.assertRaises(custody.NotHolder):
            custody.reorder(self.store, "window", [2, 3])
        self.assertEqual(self.line(), (1, [2]))

    def test_forced_release_frees_only_the_holder_and_repeats_safely(self):
        for issue in (1, 2, 3):
            self.take(issue)
        with self.assertRaises(custody.NotHolder):
            custody.force_release(self.store, "window", 2)
        custody.force_release(self.store, "window", 1)
        custody.force_release(self.store, "window", 1)
        self.assertEqual(self.line(), (2, [3]))

    def test_previous_promotion_initializer_leaves_one_trigger_for_two_waiters(self):
        for issue in (1, 2, 3):
            self.take(issue)
        legacy_promote = """UPDATE custody
            SET state = 'held', since = ((julianday('now') - 2440587.5) * 86400.0), told = 0
            WHERE seq = (SELECT MIN(seq) FROM custody WHERE resource = OLD.resource AND state = 'queued')"""
        legacy_release = f"""CREATE TRIGGER IF NOT EXISTS pass_released_custody AFTER UPDATE OF state ON custody
            WHEN OLD.state = 'held' AND NEW.state = 'released' BEGIN {legacy_promote}; END"""
        with self.store._connection as db:
            db.execute("DROP TRIGGER pass_released_custody")
            db.execute(legacy_release)
        with open_project(self.database, clock=lambda: 1000.0) as upgraded:
            with self.store._connection as db:
                db.execute(legacy_release)
            custody.release(upgraded, "window", 1, **self.owners[1])
            holder = custody.listing(upgraded, "window")["holder"]
            self.assertEqual((holder["issue"], holder["since"], self.line()), (2, 1000, (2, [3])))

    def test_a_previous_order_keeps_the_holder_and_queue_after_opened_is_removed(self):
        self.assertEqual(
            [row["name"] for row in self.store._connection.execute("PRAGMA table_info(custody)")],
            ["seq", "resource", "issue", "dispatch", "state", "since", "told"])
        database = Path(self.enterContext(TemporaryDirectory())) / "project.sqlite3"
        with open_project(database) as store:
            for issue in (1, 2, 3, 4):
                owner = {"dispatch": f"ctx_{issue}", "terminal": f"pane-{issue}"}
                session = LeaseSession(**owner, host="mac", account="", route="agent/model/effort", tier="normal")
                store.open_lease(issue, "coder", repository="team/project", stage="Coding", session=session)
                custody.take(store, "window", issue, **owner)
            store._connection.execute("ALTER TABLE custody ADD COLUMN opened INTEGER NOT NULL DEFAULT 0")
            store._connection.execute("UPDATE custody SET opened = 1 WHERE state = 'held'")
        with open_project(database) as store:
            db = store._connection
            self.assertEqual([row["name"] for row in db.execute("PRAGMA table_info(custody)")],
                             ["seq", "resource", "issue", "dispatch", "state", "since", "told"])
            self.assertEqual(list(db.execute("SELECT * FROM custody LIMIT 1").fetchone().keys()),
                             ["seq", "resource", "issue", "dispatch", "state", "since", "told"])
            before = {row["issue"]: (row["dispatch"], row["since"], row["told"]) for row in db.execute(
                "SELECT issue, dispatch, since, told FROM custody WHERE resource = 'window' AND state != 'released'")}
            with store._transaction(immediate=True):
                rows = {row["issue"]: row for row in db.execute(
                    "SELECT * FROM custody WHERE resource = ? AND state != 'released' ORDER BY seq", ("window",))}
                queued = [issue for issue, row in rows.items() if row["state"] == "queued"]
                named = [issue for issue in dict.fromkeys((4, 2)) if issue in queued]
                db.execute("DELETE FROM custody WHERE resource = ? AND state = 'queued'", ("window",))
                db.executemany(
                    "INSERT INTO custody (resource, issue, dispatch, state, since, told) VALUES (?, ?, ?, ?, ?, ?)",
                    [tuple(rows[issue])[1:] for issue in dict.fromkeys(named + queued)])
            listed = custody.listing(store, "window")
            self.assertEqual((listed["holder"]["issue"], [row["issue"] for row in listed["queue"]]), (1, [4, 2, 3]))
            after = {row["issue"]: (row["dispatch"], row["since"], row["told"]) for row in db.execute(
                "SELECT issue, dispatch, since, told FROM custody WHERE resource = 'window' AND state != 'released'")}
            self.assertEqual(after, before)
