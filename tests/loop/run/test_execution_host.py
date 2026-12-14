import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from fleet.loop.run.blocked import resolve_close
from fleet.orca.launch import launch_dispatch
from fleet.store import seats
from fleet.store.accounts import AccountsStore
from fleet.store.seat_schema import backfill_execution_host


class Listing:
    def __init__(self, listing):
        self.listing = listing
        self.calls = []

    def call(self, *args, **_options):
        self.calls.append(args)
        return self.listing


def reserve(connection, request, host, execution_host=None, uncertain=seats.BLOCKED_CLOSE):
    seats.create(connection)
    connection.execute("""INSERT INTO seat_reservations (request, agent, account, route, reserved_at, replacement)
        VALUES (?, 'claude', 'acct', 'claude/m/low', 0, ?)""", (request, request))
    seats.note_dispatch(connection, request, launch_dispatch(request), terminal=f"term_{request}", host=host,
                        worktree="/w", pane=f"pane_{request}", execution_host=execution_host)
    connection.execute("UPDATE seat_reservations SET uncertain = ? WHERE request = ?", (uncertain, request))


def execution_hosts(connection):
    return dict(connection.execute("SELECT request, execution_host FROM seat_reservations").fetchall())


class ExecutionHostBackfillTest(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.accounts = AccountsStore(Path(folder.name) / "accounts.sqlite3")

    def test_local_rows_without_a_host_become_local_and_remote_rows_stay_empty(self):
        self.accounts.reservations(reserve, "local-empty", "mac")
        self.accounts.reservations(reserve, "local-blank", "mac", "")
        self.accounts.reservations(reserve, "local-known", "mac", "runtime:kept")
        self.accounts.reservations(reserve, "remote-empty", "mac2")
        for _ in range(2):
            self.accounts.reservations(backfill_execution_host, "mac", "local")
        self.assertEqual(self.accounts.reservations(execution_hosts),
                         {"local-empty": "local", "local-blank": "local", "local-known": "runtime:kept",
                          "remote-empty": None})

    def test_backfill_requeues_only_local_launches_held_for_a_missing_host(self):
        self.accounts.reservations(reserve, "local-hostless", "mac", None, seats.HOSTLESS_LAUNCH)
        self.accounts.reservations(reserve, "local-close", "mac", None, "worker close unconfirmed")
        self.accounts.reservations(reserve, "remote-hostless", "mac2", None, seats.HOSTLESS_LAUNCH)
        self.accounts.reservations(backfill_execution_host, "mac", "local")
        held = self.accounts.reservations(
            lambda connection: dict(connection.execute("SELECT request, uncertain FROM seat_reservations").fetchall()))
        self.assertEqual(held, {"local-hostless": None, "local-close": "worker close unconfirmed",
                                "remote-hostless": seats.HOSTLESS_LAUNCH})
        self.assertEqual(self.accounts.reservations(seats.exits), set())

    def test_a_backfilled_launch_close_is_proven_when_its_terminal_is_gone(self):
        self.accounts.reservations(reserve, "k", "mac")
        self.accounts.reservations(backfill_execution_host, "mac", "local")
        [worker] = self.accounts.reservations(seats.replacements, "k")
        orca = Listing({"hostScope": {"hostIds": ["local"]}, "terminals": [{"handle": "other"}]})
        self.assertTrue(resolve_close(orca, self.accounts, worker))
        self.assertEqual(orca.calls, [("terminal", "list", "--worktree", "path:/w", "--limit", "1000")])
        self.assertTrue(self.accounts.reservations(seats.verified_exit, launch_dispatch("k"), "mac", "term_k"))

    def test_a_launch_close_is_not_proven_while_its_terminal_is_listed(self):
        self.accounts.reservations(reserve, "k", "mac", "local")
        [worker] = self.accounts.reservations(seats.replacements, "k")
        orca = Listing({"hostScope": {"hostIds": ["local"]}, "terminals": [{"handle": "term_k"}]})
        self.assertFalse(resolve_close(orca, self.accounts, worker))
        self.assertFalse(self.accounts.reservations(seats.verified_exit, launch_dispatch("k"), "mac", "term_k"))

    def test_a_remote_launch_left_without_a_host_is_never_proven(self):
        self.accounts.reservations(reserve, "k", "mac2")
        self.accounts.reservations(backfill_execution_host, "mac", "local")
        [worker] = self.accounts.reservations(seats.replacements, "k")
        orca = Listing({"hostScope": {"hostIds": ["local"]}, "terminals": []})
        self.assertFalse(resolve_close(orca, self.accounts, worker))
        self.assertEqual(orca.calls, [])
