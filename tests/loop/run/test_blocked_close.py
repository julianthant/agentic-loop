from dataclasses import replace
from threading import Event
from unittest.mock import patch

from fleet.loop.run.custody import reconcile, replacement_lock, stop_confirmed
from fleet.orca import OrcaError
from fleet.store import LeaseSession, open_project, seats
from fleet.tracking.api import Project, Tracking
from fleet.tracking.api.leases import write_lease

from .support import REPO, row
from .test_rounds import RoundCase


class BlockedCloseTest(RoundCase):
    def test_dependency_resume_excludes_seat_cleanup_until_the_stop_check_finishes(self):
        self.tracking.rows.append(row(2, status="Done") | {"state": "closed"})
        self.assertEqual(self.invoke("--blocked", "Waiting on: issue:2")[0], 0)
        [prior] = self.accounts.reservations(seats.replacements)
        remaining = []

        def check_stop(*args, **kwargs):
            reconcile(self.orcas, self.accounts, self.loop.machine["accounts"])
            remaining.extend(self.accounts.reservations(seats.replacements))
            return stop_confirmed(*args, **kwargs)

        with (patch("fleet.loop.run.reconcile", return_value=[]),
              patch("fleet.loop.run.rounds.stop_confirmed", side_effect=check_stop)):
            self.check()
        self.assertEqual(remaining, [prior])
        self.assertEqual(len(self.leases()), 1)
        reconcile(self.orcas, self.accounts, self.loop.machine["accounts"])
        self.assertEqual(self.accounts.reservations(seats.replacements), [])

    def test_resume_waits_for_tracking_to_finish_closing_the_departing_coder(self):
        self.tracking.rows.append(row(2, status="Done") | {"state": "closed"})
        orca = self.orcas["mac"]
        close = orca.close_terminal
        attempted = Event()
        excluded = []

        def resume_lock(*args):
            try:
                with replacement_lock(*args, blocking=False):
                    excluded.append(False)
            except BlockingIOError:
                excluded.append(True)
            attempted.set()
            return replacement_lock(*args)

        def during_close(terminal):
            self.loop.check()
            attempted.wait(5)
            close(terminal)

        with (patch("fleet.loop.run.rounds.replacement_lock", side_effect=resume_lock),
              patch.object(orca, "close_terminal", side_effect=during_close)):
            self.assertEqual(self.invoke("--blocked", "Waiting on: issue:2")[0], 0)
            self.jobs.wait(5)
        self.assertEqual(excluded, [True])
        self.assertEqual(len(self.leases()), 1)
        self.assertEqual(self.accounts.uncertain_launches(self.project.database), [])

    def test_confirmed_blocked_exit_survives_a_retained_worker_with_a_stale_handle(self):
        self.tracking.rows.append(row(2, status="Done") | {"state": "closed"})
        [lease] = self.leases()
        old = lease.session
        orca = self.orcas["mac"]
        self.assertEqual(self.invoke("--blocked", "Waiting on: issue:2")[0], 0)
        retained = {"worker": {"state": "stopped", "agentTerminalHandle": old.terminal}}
        with (patch.object(orca, "stop_target", return_value=retained),
              patch.object(orca, "stop_worker", side_effect=OrcaError("stale", "terminal_handle_stale")) as stop):
            self.check()
            stop.assert_not_called()
            self.assertEqual(len(self.leases()), 1)
            self.assertFalse(stop_confirmed(orca, self.accounts, old.dispatch, old.terminal, host="pc"))
            self.assertFalse(stop_confirmed(orca, self.accounts, old.dispatch, "other", host=old.host))

    def test_paired_done_checks_the_loop_hosts_other_projects_after_releasing(self):
        [lease] = self.leases()
        paired = replace(lease.session, host="pc")
        other = self.dir / "second.db"
        with open_project(self.project.database) as store:
            store.replace_session(1, "coder", paired)
        with open_project(other) as store:
            store.open_lease(2, "coder", repository=REPO, stage="Coding",
                             session=replace(paired, dispatch="ctx_new"))
        tracking = Tracking({REPO: Project(self.project.database)}, self.poller, accounts_database=self.accounts.path)
        self.accounts.reservations(seats.serve, [self.project.database, other])

        def complete(resource, body, **kwargs):
            return write_lease(tracking, REPO, 1, body)

        with patch("fleet.cli.done.api", complete), patch("fleet.loop.run.blocked.Orca") as call:
            code, output = self.invoke("--blocked", "Waiting for a decision")
        self.assertEqual(code, 0, output)
        self.assertEqual(self.leases(), [])
        call.assert_not_called()
        self.assertFalse(any(name == "close_terminal" for name, _ in self.orcas["mac"].calls))
        [entry] = self.accounts.uncertain_launches(self.project.database)
        self.assertIn("claim", entry["reason"])

    def test_resume_cannot_stop_the_same_worker_reclaimed_in_its_original_slot(self):
        self.tracking.rows.append(row(2, status="Done") | {"state": "closed"})
        orca = self.orcas["mac"]
        refusal = OrcaError("close refused")
        refusal.refused = True
        with patch.object(orca, "close_terminal", side_effect=refusal):
            self.assertEqual(self.invoke("--blocked", "Waiting on: issue:2")[0], 0)

        def reclaim(*args, **kwargs):
            self.open_lease(age=0)
            return stop_confirmed(*args, **kwargs)

        with (patch("fleet.loop.run.rounds.stop_confirmed", side_effect=reclaim) as check,
              patch.object(orca, "stop_worker") as stop):
            self.check()
        check.assert_called_once()
        stop.assert_not_called()
        self.assertEqual(self.starts(), [])
        self.assertEqual([lease.session.dispatch for lease in self.leases()], ["ctx_old_1"])

    def test_lost_close_reply_waits_for_exact_read_only_exit_proof(self):
        self.tracking.rows.append(row(2, status="Done") | {"state": "closed"})
        orca = self.orcas["mac"]
        close = orca.close_terminal
        [lease] = self.leases()
        old = lease.session

        def lost(handle):
            close(handle)
            raise OrcaError("reply lost", "runtime_timeout")

        with patch.object(orca, "close_terminal", side_effect=lost) as sent:
            self.assertEqual(self.invoke("--blocked", "Waiting on: issue:2")[0], 0)
        sent.assert_called_once_with(old.terminal)
        worker = {"state": "ready", "dispatchId": old.dispatch, "agentTerminalHandle": old.terminal}
        with (patch.object(orca, "worker_state", return_value={"worker": worker}),
              patch.object(orca, "stop_worker") as stop, patch.object(orca, "close_terminal") as retry):
            self.check()
            self.assertEqual(self.leases(), [])
            self.assertEqual(len(self.accounts.uncertain_launches(self.project.database)), 1)
            worker.update(state="stopped", agentTerminalHandle="different")
            self.clock.now += 61
            self.check()
            self.assertEqual(self.leases(), [])
            worker["agentTerminalHandle"] = old.terminal
            self.clock.now += 121
            self.check()
            stop.assert_not_called()
            retry.assert_not_called()
        self.assertEqual(len(self.leases()), 1)
        self.assertEqual(self.accounts.uncertain_launches(self.project.database), [])
        reconcile(self.orcas, self.accounts, self.loop.machine["accounts"])
        self.assertEqual(self.accounts.reservations(seats.replacements), [])

    def test_exit_does_not_follow_a_changed_receipt_or_another_reservation(self):
        [lease] = self.leases()
        old = lease.session
        self.assertEqual(self.invoke("--blocked", "Waiting on: issue:2")[0], 0)
        [prior] = self.accounts.reservations(seats.replacements)
        self.accounts.reservations(seats.note_dispatch, prior["request"], old.dispatch, host=old.host, terminal="changed")
        changed = replace(lease, session=replace(old, host="pc"))
        orca = self.orcas["mac"]
        with patch.object(orca, "stop_target", side_effect=OrcaError("cannot verify")):
            self.assertFalse(stop_confirmed(orca, self.accounts, old.dispatch, "changed", host=old.host))
            self.accounts.reservations(seats.predecessor, self.project.database, changed, "later", self.clock.now + 60)
            self.assertFalse(stop_confirmed(orca, self.accounts, old.dispatch, old.terminal, host="pc"))
        self.assertTrue(all(item["exited_at"] is None for item in self.accounts.reservations(seats.replacements)))
        self.assertNotIn(old.dispatch, self.accounts.reservations(seats.exits))
        self.assertTrue(self.accounts.reservations(seats.verified_exit, old.dispatch, old.host, old.terminal))
        self.assertTrue(stop_confirmed(orca, self.accounts, old.dispatch, old.terminal, host=old.host))

    def test_ci_and_landing_polls_never_reissue_a_close_after_a_lost_reply(self):
        from fleet.loop.run import landing, rounds

        self.push()
        state = self.ticket()
        orca = self.orcas[state.host]
        with open_project(self.project.database) as store:
            if parked := store.parked_coder(1):
                store.forget_parked_coder(parked)
        worker = {"dispatchId": state.dispatch, "agentTerminalHandle": state.terminal, "state": "ready"}
        close = orca.stop_worker

        def lost(dispatch, *, terminal):
            close(dispatch, terminal=terminal)
            raise OrcaError("close reply lost", "runtime_timeout")

        with (patch.object(orca, "worker_state", return_value={"worker": worker}),
              patch.object(orca, "stop_worker", side_effect=lost) as sent):
            for _ in range(2):
                with self.assertRaisesRegex(OrcaError, "handed off CI"):
                    rounds.check_ci(self.loop, self.project, state)
                with self.assertRaisesRegex(landing.LandingWait, "outgoing worker"):
                    landing.advance_landing(self.loop, self.project, state)
            sent.assert_called_once_with(state.dispatch, terminal=state.terminal)
            self.assertEqual(len(self.accounts.uncertain_launches(self.project.database)), 1)
            worker["state"] = "stopped"
            rounds.check_ci(self.loop, self.project, state)
            sent.assert_called_once()
        self.assertEqual(self.accounts.uncertain_launches(self.project.database), [])

    def test_backstop_remembers_a_lost_close_without_a_launch_reservation(self):
        from fleet.loop.run.backstop import _publish_wait

        session = self.leases()[0].session
        with open_project(self.project.database) as store:
            store.complete_round(REPO, 1, dispatch=session.dispatch, terminal=session.terminal,
                                 branch="task/a", worktree=str(self.worktree), blocked="Waiting on: issue:2")
        state = self.ticket()
        self.assertFalse(self.accounts.reservations(seats.stop_evidence, state.dispatch))
        self.tracking.rows[0]["blocked_by"] = [{"number": 2, "state": "OPEN"}]
        orca = self.orcas[state.host]
        worker = {"state": "ready", "agentTerminalHandle": session.terminal, "dispatchId": session.dispatch}
        with (patch.object(orca, "terminal_alive", return_value=True),
              patch.object(orca, "worker_state", return_value={"worker": worker}),
              patch.object(orca, "stop_worker", side_effect=OrcaError("reply lost")) as stop,
              patch.object(orca, "close_terminal") as close):
            for _ in range(2):
                _publish_wait(self.project, self.tracking, orca, state, {(REPO.casefold(), 2)}, None, self.accounts)
            stop.assert_called_once_with(session.dispatch, terminal=session.terminal)
            close.assert_not_called()
            [entry] = self.accounts.uncertain_launches(self.project.database)
            self.assertEqual((entry["issue"], entry["host"], entry["reason"]), (1, session.host, seats.BLOCKED_CLOSE))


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
                scope = {"hostScope": {"hostIds": self.scope}} if self.scope else {}
                return scope | {"truncated": False,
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

    def test_a_list_scoped_to_the_recorded_host_without_the_worker_settles_it(self):
        self.rows = [PEER, {"handle": "term_unknown"}]
        self.settles(seats.BLOCKED_CLOSE, TIMEOUT)
