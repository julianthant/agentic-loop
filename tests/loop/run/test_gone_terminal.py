from unittest.mock import patch

from fleet.orca import OrcaError
from fleet.store import LeaseSession, open_project, seats

from .support import REPO, row
from .test_rounds import RoundCase


GONE = OrcaError("stale", "terminal_handle_stale")
LIVE = {"return_value": {"terminal": {"connected": True}}}
UNCERTAIN = (seats.BLOCKED_CLOSE, "agent launch receipt lacks an execution host",
             "worker identity has a competing claim")
PANE = {"tabId": "tab_old", "leafId": "leaf_old"}
PEER = {"handle": "term_peer", "dispatchId": "ctx_peer", "tabId": "tab_peer", "leafId": "leaf_peer"}
TIMEOUT = {"side_effect": OrcaError("timed out", "runtime_timeout")}
EVIDENCE = (
    ("connected show", LIVE, [PEER], ["local"]),
    ("show timeout with the pane under another handle", TIMEOUT, [PEER, {"handle": "term_moved"} | PANE], ["local"]),
    ("stale show with a moved handle lacking pane key and dispatch", {"side_effect": GONE},
     [PEER, {"handle": "term_moved"} | PANE], ["local"]),
    ("stale show with the handle still listed", {"side_effect": GONE}, [PEER, "old"], ["local"]),
    ("unreachable paired host", {"side_effect": OrcaError("SSH could not reach the Orca account host")}, [], ["local"]),
    ("unreachable host", {"side_effect": OrcaError("host did not answer")}, [PEER], ["local"]),
    ("stale show with a list scoped away from the recorded host", {"side_effect": GONE}, [], ["runtime:other"]),
    ("show timeout with a list scoped away from the recorded host", TIMEOUT, [PEER], ["runtime:other"]),
    ("stale show with a list lacking a host scope", {"side_effect": GONE}, [], None),
)
UNSCOPED = (
    ("stale show with an empty scoped list", {"side_effect": GONE}, [], ["local"]),
    ("stale show with a row lacking identity", {"side_effect": GONE}, [PEER, {"handle": "term_unknown"}], ["local"]),
)


class GoneTerminalCase(RoundCase):
    owner = None
    worktree_error = None
    truncated = False

    def setUp(self):
        super().setUp()
        self.tracking.rows.append(row(2, status="Done") | {"state": "closed"})
        self.orca = self.orcas["mac"]
        self.old = self.leases()[0].session
        self.rows, self.scope = [PEER], ["local"]
        lost = OrcaError("reply lost", "runtime_timeout")
        with patch.object(self.orca, "close_terminal", side_effect=lost):
            self.assertEqual(self.invoke("--blocked", "Waiting on: issue:2", owner=self.owner)[0], 0)
        self.assertEqual(self.leases(), [])
        call = self.orca.call
        old = {"handle": self.old.terminal, "dispatchId": self.old.dispatch}

        def listing(*args, **kwargs):
            if args[:2] == ("terminal", "list"):
                if "--worktree" in args and self.worktree_error:
                    raise OrcaError("worktree listing failed", self.worktree_error)
                scope = {"hostScope": {"hostIds": self.scope}} if self.scope else {}
                return scope | {"truncated": self.truncated,
                                "terminals": [old if entry == "old" else entry for entry in self.rows]}
            return call(*args, **kwargs)

        self.enterContext(patch.object(self.orca, "call", side_effect=listing))

    def reason(self, reason):
        self.seat(uncertain=reason)
        [entry] = self.accounts.uncertain_launches(self.project.database)
        self.assertEqual(entry["reason"], reason)

    def seat(self, **fields):
        for column, value in fields.items():
            self.accounts.reservations(lambda connection: connection.execute(
                f"UPDATE seat_reservations SET {column} = ? WHERE uncertain IS NOT NULL", (value,)))

    def exited(self):
        return self.accounts.reservations(seats.verified_exit, self.old.dispatch, self.old.host, self.old.terminal)

    def settles(self, reason, show=None):
        self.reason(reason)
        with patch.object(self.orca, "show_terminal", **(show or {"side_effect": GONE})):
            self.check()
            self.assertEqual(self.accounts.uncertain_launches(self.project.database), [])
            self.assertEqual(len(self.leases()), 1)
            self.assertTrue(self.exited())
            started = self.starts()
            self.check()
        self.assertEqual(len(self.leases()), 1)
        self.assertEqual(self.starts(), started)

    def stays(self, reason, show):
        self.reason(reason)
        with patch.object(self.orca, "show_terminal", **show):
            self.check()
            self.check()
        self.assertEqual(len(self.accounts.uncertain_launches(self.project.database)), 1)
        self.assertEqual((self.leases(), self.starts()), ([], []))
        self.assertFalse(self.exited())

    def settles_closed_ticket(self):
        self.tracking.rows[0]["state"] = "closed"
        self.rows = [PEER, "old"]
        self.check()
        with open_project(self.project.database) as store:
            self.assertIsNone(store.ticket_round(REPO, 1))
        self.assertEqual(len(self.accounts.uncertain_launches(self.project.database)), 1)
        self.clock.now += 3 * 86400
        self.rows = [PEER]
        with patch.object(self.orca, "show_terminal", side_effect=GONE):
            self.check()
        self.assertEqual(self.accounts.uncertain_launches(self.project.database), [])
        self.assertEqual((self.leases(), self.starts()), ([], []))


class EvidenceTests:
    def test_evidence_short_of_a_gone_verdict_never_settles_a_stale_replacement(self):
        for name, show, rows, scope in self.evidence:
            for reason in UNCERTAIN:
                with self.subTest(evidence=name, reason=reason):
                    self.rows, self.scope = rows, scope
                    self.stays(reason, show)

    def test_a_refused_close_retries_its_guarded_stop_until_it_succeeds(self):
        self.reason(seats.CLOSE_REFUSED)
        refusal = OrcaError("stop failed")
        refusal.refused = True
        self.enterContext(patch.object(self.orca, "show_terminal", **LIVE))
        with patch.object(self.orca, "stop_worker", side_effect=refusal) as stop:
            self.check()
            self.assertEqual((stop.call_count, self.starts(), self.leases()), (1, [], []))
        self.clock.now += 61
        self.check()
        self.assertEqual((len(self.starts()), len(self.leases())), (1, 1))


class GoneTerminalTest(EvidenceTests, GoneTerminalCase):
    evidence = EVIDENCE + UNSCOPED

    def test_stale_terminal_settles_an_unconfirmed_blocked_close_and_resumes_the_round(self):
        self.settles(seats.BLOCKED_CLOSE)

    def test_stale_terminal_settles_a_launch_receipt_without_an_execution_host(self):
        self.seat(execution_host=None)
        [worker] = [w for w in self.accounts.reservations(seats.replacements) if w["dispatch"] == self.old.dispatch]
        self.assertIsNone(worker["execution_host"])
        self.settles("agent launch receipt lacks an execution host")

    def test_stale_terminal_settles_a_competing_claim(self):
        self.settles("worker identity has a competing claim")

    def test_unreachable_listing_keeps_a_stale_handle_uncertain(self):
        self.reason(UNCERTAIN[2])
        with (patch.object(self.orca, "show_terminal", side_effect=GONE),
              patch.object(self.orca, "call", side_effect=OrcaError("host did not answer"))):
            self.check()
            self.check()
        self.assertEqual(len(self.accounts.uncertain_launches(self.project.database)), 1)
        self.assertEqual(self.leases(), [])

    def test_closed_ticket_with_no_round_settles_its_old_entry(self):
        self.settles_closed_ticket()


class LaunchedGoneTerminalTest(EvidenceTests, GoneTerminalCase):
    owner = ("launch-old_1", "term_old_1")
    evidence = EVIDENCE

    def setUp(self):
        super().setUp()
        self.seat(worktree="/repo-worktrees/old", pane="tab_old:leaf_old", execution_host="local")

    def open_lease(self, **kwargs):
        def launched(dispatch, *rest):
            return LeaseSession(dispatch.replace("ctx_", "launch-"), *rest)

        with patch("tests.loop.run.support.LeaseSession", side_effect=launched):
            super().open_lease(**kwargs)

    def test_the_lease_is_a_launched_worker(self):
        self.assertTrue(self.old.dispatch.startswith("launch-"))

    def test_a_handle_alone_cannot_exclude_the_worker_after_a_show_timeout(self):
        self.rows = [PEER, {"handle": "term_unknown"}]
        self.stays(seats.BLOCKED_CLOSE, TIMEOUT)

    def test_a_list_scoped_to_the_recorded_host_without_the_worker_settles_it(self):
        self.rows = [PEER, {"handle": "term_unknown", "tabId": "tab_old", "leafId": "leaf_other"}]
        self.settles(seats.BLOCKED_CLOSE, TIMEOUT)

    def test_removed_worktree_allows_a_blocked_round_to_resume_on_the_first_check(self):
        self.worktree_error = "selector_not_found"
        self.settles(seats.BLOCKED_CLOSE)

    def test_removed_worktree_allows_a_closed_ticket_without_a_round_to_settle(self):
        self.worktree_error = "selector_not_found"
        self.settles_closed_ticket()

    def test_removed_worktree_still_requires_host_wide_proof(self):
        self.worktree_error = "selector_not_found"
        for rows, scope, truncated in (
            ([PEER, {"handle": "term_moved"} | PANE], ["local"], False),
            ([PEER], ["runtime:other"], False),
            ([PEER], ["local"], True),
        ):
            with self.subTest(rows=rows, scope=scope, truncated=truncated):
                self.rows, self.scope, self.truncated = rows, scope, truncated
                self.stays(seats.BLOCKED_CLOSE, {"side_effect": GONE})

    def test_worktree_timeout_does_not_fall_back_to_a_host_wide_list(self):
        self.worktree_error = "runtime_timeout"
        self.stays(seats.BLOCKED_CLOSE, {"side_effect": GONE})
