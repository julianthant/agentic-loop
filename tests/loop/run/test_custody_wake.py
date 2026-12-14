from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from fleet.loop.decide import DEAD_AGE
from fleet.loop.run import custody_wake, questions
from fleet.loop.run.backstop import PROGRESS_PROMPT
from fleet.loop.run.custody import watch_exits
from fleet.loop.run.inputs import read_ticket
from fleet.store import DecisionsStore, custody, events, open_project
from fleet.tracking.api import Project, Tracking
from fleet.tracking.api.leases import write_lease
from tests.loop.run.support import LoopCase, row
from tests.loop.run.test_harness import shown


class CustodyWakeTest(LoopCase):
    def setUp(self):
        super().setUp()
        self.tracking.rows = [row(issue, "In Progress") for issue in (1, 2, 3)]
        for issue in (1, 2, 3):
            self.open_lease(age=0, issue=issue)
        self.sessions = {lease.issue: lease.session for lease in self.leases()}
        for issue in (1, 2, 3):
            self.custody(custody.take, issue)

    def custody(self, action, issue, resource="window"):
        session = self.sessions[issue]
        with open_project(self.project.database, clock=self.clock) as store:
            action(store, resource, issue, dispatch=session.dispatch, terminal=session.terminal)

    def mailed(self):
        return [fields["to"] for name, fields in self.orcas["mac"].calls if name == "send_mail"]

    def acted_on(self):
        return {record["issue"] for record in self.check()["actions"] if record["kind"] in ("prompt", "restart")}

    def handoff(self, issue):
        lease = next(lease for lease in self.leases() if lease.issue == issue)
        with open_project(self.project.database, clock=self.clock) as store:
            store.replace_session(issue, "coder", replace(lease.session, dispatch="ctx_new", terminal="term_new"),
                                  previously=lease.session, log="handed_off")

    def wake(self):
        jobs = []
        with patch.object(self.loop.jobs, "submit", lambda key, work: jobs.append(work)), \
                open_project(self.project.database, clock=self.clock) as store:
            tickets = {ticket.issue: ticket for ticket, _ in
                       (read_ticket(row, self.loop.machine["tiers"]) for row in self.tracking.rows)}
            exempt = custody_wake.wake(self.loop, self.project, store, tickets, self.clock.now)
        return exempt, jobs

    def scheduled_mail(self):
        return self.wake()[1]

    def test_successor_of_a_restarted_waiter_is_not_parked_on_the_old_entry(self):
        old = next(lease for lease in self.leases() if lease.issue == 2)
        with open_project(self.project.database, clock=self.clock) as store:
            store.restart_session(old, replace(old.session, dispatch="ctx_new", terminal="term_new"))
        self.assertNotIn("ctx_new", self.wake()[0])
        successor = next(lease for lease in self.leases() if lease.issue == 2)
        result = questions._claim(self.project, successor, None, False, "tok", clock=self.clock)
        self.assertNotEqual(result, "the ticket is queued for a resource")

    def test_delayed_mail_is_dropped_after_the_holder_released(self):
        self.custody(custody.release, 1)
        (job,) = self.scheduled_mail()
        self.custody(custody.take, 2)
        self.custody(custody.release, 2)
        job()
        self.assertEqual(self.mailed(), [])
        self.check()
        self.assertEqual(self.mailed(), ["term_old_3"])

    def test_delayed_mail_is_dropped_after_the_holder_was_replaced(self):
        self.custody(custody.release, 1)
        (job,) = self.scheduled_mail()
        self.handoff(2)
        job()
        self.assertEqual(self.mailed(), [])
        self.check()
        self.assertEqual(self.mailed(), ["term_new"])

    def test_delayed_mail_is_dropped_after_the_lease_ended(self):
        self.custody(custody.release, 1)
        (job,) = self.scheduled_mail()
        with open_project(self.project.database) as store:
            store.delete_lease(2, "coder")
        job()
        self.assertEqual(self.mailed(), [])

    def test_replacement_waiter_is_not_prompted_or_restarted(self):
        self.handoff(3)
        self.clock.now += DEAD_AGE
        self.assertEqual(self.acted_on(), {1})

    def test_queued_sessions_get_no_progress_prompt(self):
        self.loop.progress_window = 30
        self.clock.now += 60
        self.check()
        prompted = [fields["terminal"] for name, fields in self.orcas["mac"].calls
                    if name == "send_text" and fields["text"] == PROGRESS_PROMPT]
        self.assertEqual(prompted, ["term_old_1"])

    def test_release_wakes_exactly_the_next_session_once(self):
        self.check()
        self.assertEqual(self.mailed(), [])
        self.custody(custody.release, 1)
        self.check()
        self.check()
        self.assertEqual(self.mailed(), ["term_old_2"])

    def test_queued_sessions_are_not_prompted_or_restarted(self):
        self.clock.now += DEAD_AGE
        self.assertEqual(self.acted_on(), {1})

    def test_woken_holder_gets_a_renewed_lease(self):
        self.clock.now += DEAD_AGE
        self.custody(custody.release, 1)
        self.check()
        renewed = {lease.issue: lease.updated_at for lease in self.leases()}
        self.assertEqual(renewed[2], self.clock.now)
        self.assertLess(renewed[3], self.clock.now)

    def test_replacement_holder_is_told(self):
        self.check()
        self.handoff(1)
        self.check()
        self.assertEqual(self.mailed(), ["term_new"])

    def test_live_handoff_keeps_custody_after_the_old_dispatch_exits(self):
        self.custody(custody.take, 2, "copy")
        self.custody(custody.take, 1, "copy")
        self.handoff(1)
        events.confirm_exit(self.project.database, self.sessions[1].dispatch, self.clock.now)
        self.check()
        self.assertEqual(self.line(), (1, [2, 3]))
        self.assertEqual(self.line("copy"), (2, [1]))
        self.assertEqual(self.mailed(), ["term_new"])

    def test_same_dispatch_terminal_replacement_gets_its_own_mail(self):
        self.custody(custody.release, 1)
        (job,) = self.scheduled_mail()
        lease = next(lease for lease in self.leases() if lease.issue == 2)
        with open_project(self.project.database, clock=self.clock) as store:
            store.restart_session(lease, replace(lease.session, terminal="term_same"))
        job()
        self.assertEqual(self.mailed(), [])
        self.check()
        self.assertEqual(self.mailed(), ["term_same"])
        requests = [fields["request"] for name, fields in self.orcas["mac"].calls if name == "send_mail"]
        self.assertIn("term_same", requests[0])

    def test_grant_mail_tells_the_recipient_to_confirm_before_use(self):
        self.custody(custody.release, 1)
        self.check()
        (body,) = [fields["body"] for name, fields in self.orcas["mac"].calls if name == "send_mail"]
        self.assertIn("fleet custody take window", body)

    def test_promoted_coder_is_not_admitted_before_its_grant_is_delivered(self):
        self.custody(custody.release, 1)
        lease = next(lease for lease in self.leases() if lease.issue == 2)
        result = questions._claim(self.project, lease, None, False, "tok")
        self.assertEqual(result, "the ticket is queued for a resource")

    def test_exited_promoted_coder_is_still_recoverable(self):
        self.custody(custody.release, 1)
        lease = next(lease for lease in self.leases() if lease.issue == 2)
        lease = replace(lease, harness={"confirmed_exit": True})
        with open_project(self.project.database) as store:
            self.assertFalse(custody.parked(store, 2, exited=lease.exited))

    def test_promoted_coder_restarts_while_queued_elsewhere_and_awaiting_exit_receipt(self):
        self.custody(custody.take, 1, "copy")
        self.custody(custody.take, 2, "copy")
        old = self.sessions[2]
        orca = self.orcas["mac"]
        orca.harness[old.dispatch] = shown(self.clock, verdict="exited")
        orca.harness[old.dispatch]["terminal"]["connected"] = False
        with patch.object(events, "confirm_exit"):
            self.check()
            self.assertEqual(orca.workers, [])
            self.custody(custody.release, 1)
            self.check()
            [worker] = orca.workers
            replacement = next(lease for lease in self.leases() if lease.issue == 2)
            self.assertEqual(replacement.session.dispatch, worker["dispatchId"])
            self.assertNotEqual(replacement.session.dispatch, old.dispatch)
            self.assertEqual(self.line(), (2, [3]))
            self.assertEqual(self.line("copy"), (1, [2]))
            self.assertEqual(self.mailed(), [])
        events.confirm_exit(self.project.database, old.dispatch, self.clock.now)
        self.check()
        self.assertEqual(self.line(), (3, []))
        self.assertEqual(self.line("copy"), (1, []))
        self.assertEqual(self.mailed(), ["term_old_3"])

    def test_paused_loop_keeps_the_grant_pending_until_resume(self):
        self.custody(custody.release, 1)
        self.loop.paused = True
        self.check()
        self.assertEqual(self.mailed(), [])
        self.loop.paused = False
        self.check()
        self.assertEqual(self.mailed(), ["term_old_2"])

    def test_pause_after_scheduling_keeps_the_grant_pending(self):
        self.custody(custody.release, 1)
        (job,) = self.scheduled_mail()
        self.loop.paused = True
        job()
        self.assertEqual(self.mailed(), [])
        self.loop.paused = False
        self.check()
        self.assertEqual(self.mailed(), ["term_old_2"])

    def exit_coder(self, issue):
        self.orcas["mac"].harness[self.sessions[issue].dispatch] = shown(self.clock, verdict="exited")
        self.check()
        self.check()

    def line(self, resource="window"):
        with open_project(self.project.database) as store:
            listed = custody.listing(store, resource)
        return listed["holder"]["issue"], [row["issue"] for row in listed["queue"]]

    def test_exited_holder_is_dropped_and_the_next_session_woken(self):
        self.exit_coder(1)
        self.assertEqual(self.line(), (2, [3]))
        self.assertEqual(self.mailed(), ["term_old_2"])

    def test_delayed_exit_receipt_drops_custody_after_restart(self):
        self.check_delayed_exit_after_restart({"liveness": "exited"})

    def test_successor_exit_does_not_release_the_predecessors_custody(self):
        self.custody(custody.take, 2, "copy")
        self.custody(custody.take, 1, "copy")
        old = next(lease for lease in self.leases() if lease.issue == 1)
        successor = replace(old.session, dispatch="ctx_new", terminal="term_new")
        with open_project(self.project.database, clock=self.clock) as store:
            self.assertTrue(store.restart_session(old, successor))
        events.confirm_exit(self.project.database, successor.dispatch, self.clock.now)
        self.wake()
        self.assertEqual(self.line(), (1, [2, 3]))
        self.assertEqual(self.line("copy"), (2, [1]))
        events.confirm_exit(self.project.database, old.session.dispatch, self.clock.now)
        self.assertEqual(self.line(), (2, [3]))
        self.assertEqual(self.line("copy"), (2, []))

    def test_exit_watch_follows_a_terminal_replacement_before_a_new_dispatch_restarts(self):
        old = next(lease for lease in self.leases() if lease.issue == 1)
        replacement = replace(old.session, terminal="term_same")

        def exited_during_replacement(_orca, dispatch, known):
            if dispatch != replacement.dispatch:
                return False
            self.assertEqual(known["terminal"], old.session.terminal)
            with open_project(self.project.database, clock=self.clock) as store:
                self.assertTrue(store.restart_session(old, replacement))
            return True

        with patch("fleet.loop.run.custody.gone", side_effect=exited_during_replacement):
            watch_exits(self.orcas, self.accounts, self.project.database, set(), ())
        self.assertEqual(self.line(), (1, [2, 3]))
        with open_project(self.project.database, clock=self.clock) as store:
            current = next(lease for lease in store.list_leases() if lease.issue == 1)
            self.assertTrue(store.restart_session(current, replace(replacement, dispatch="ctx_new", terminal="term_new")))

        def replacement_exited(_orca, dispatch, known):
            if dispatch != replacement.dispatch:
                return False
            self.assertEqual(known["terminal"], replacement.terminal)
            return True

        with patch("fleet.loop.run.custody.gone", side_effect=replacement_exited):
            watch_exits(self.orcas, self.accounts, self.project.database, set(), ())
        self.assertEqual(self.line(), (2, [3]))

    def test_restart_without_an_observation_drops_custody_on_exit(self):
        self.check_delayed_exit_after_restart(None)

    def test_restart_after_a_live_observation_drops_custody_on_exit(self):
        self.check_delayed_exit_after_restart({"liveness": "live", "connected": True})

    def test_restart_after_a_disconnected_observation_drops_custody_on_exit(self):
        self.check_delayed_exit_after_restart({"connected": False})

    def check_delayed_exit_after_restart(self, observation):
        self.custody(custody.take, 2, "copy")
        self.custody(custody.take, 1, "copy")
        old = next(lease for lease in self.leases() if lease.issue == 1)
        with open_project(self.project.database, clock=self.clock) as store:
            if observation is not None:
                store.record_harness(old, {**observation, "observed_at": self.clock.now})
            self.assertTrue(store.restart_session(old, replace(old.session, dispatch="ctx_new", terminal="term_new")))
        self.check()
        self.assertEqual(self.line(), (1, [2, 3]))
        self.assertEqual(self.mailed(), [])
        events.confirm_exit(self.project.database, old.session.dispatch, self.clock.now)
        self.check()
        self.assertEqual(self.line(), (2, [3]))
        self.assertEqual(self.line("copy"), (2, []))
        self.assertEqual(self.mailed(), ["term_old_2"])

    def check_after_settlement(self, settle=None):
        request = self.accounts.request_check("loop")["request_id"]
        if settle is None:
            with patch.object(self.orcas["mac"], "worker_state", return_value={}):
                self.check(request)
        else:
            self.assertEqual(self.scheduled_mail(), [])
            settle()
            self.accounts.record_check("loop", {"checked_at": self.clock.now, "request_id": request})
        self.assertEqual(self.line(), (2, [3]))
        self.assertEqual(self.mailed(), [])
        follow_up = self.accounts.check_state("loop")
        self.assertTrue(follow_up["pending"])
        self.assertGreater(follow_up["request_id"], request)
        self.check(follow_up["request_id"])
        self.assertEqual(self.mailed(), ["term_old_2"])

    def test_automatic_release_requests_an_immediate_custody_wake(self):
        self.tracking.rows[0]["labels"] = [{"name": "later"}]
        self.check_after_settlement()

    def test_exit_watcher_requests_an_immediate_custody_wake(self):
        self.orcas["mac"].harness[self.sessions[1].dispatch] = shown(self.clock, verdict="exited")
        self.check_after_settlement(
            lambda: watch_exits(self.orcas, self.accounts, self.project.database, set(), ())
        )

    def test_closed_ticket_finish_requests_an_immediate_custody_wake(self):
        ticket = self.tracking.rows[0]
        ticket["state"] = "closed"
        ticket["pull_request"] = {"number": 10, "state": "MERGED", "repository": {"nameWithOwner": "other/project"}}
        self.check_after_settlement()
        self.assertEqual(ticket["card"]["status"], {"name": "Done"})

    def test_exited_waiter_leaves_every_queue_and_is_restarted(self):
        self.custody(custody.take, 1, "copy")
        self.custody(custody.take, 2, "copy")
        self.exit_coder(2)
        self.assertEqual(self.line(), (1, [3]))
        self.assertEqual(self.line("copy"), (1, []))
        self.assertEqual(len(self.orcas["mac"].workers), 1)

    def test_ended_lease_wakes_the_next_session(self):
        with open_project(self.project.database) as store:
            store.delete_lease(1, "coder")
        self.check()
        self.assertEqual(self.line(), (2, [3]))
        self.assertEqual(self.mailed(), ["term_old_2"])

    def test_manual_finish_delete_requests_an_immediate_custody_wake(self):
        repo = self.project.repository
        tracking = Tracking({repo: Project(self.project.database)}, None, accounts_database=self.accounts.path)
        session = self.sessions[1]
        delete = {"action": "delete", "role": "coder", "dispatch": session.dispatch, "terminal": session.terminal}
        self.check_after_settlement(lambda: write_lease(tracking, repo, 1, delete))

    def limit(self, extra=""):
        example = Path(__file__).resolve().parents[3] / "docs" / "config" / "fleet.toml"
        (self.dir / "fleet.toml").write_text(example.read_text() + f'\n[custody.window]\nhost = "laptop"\n{extra}')

    def overdue(self):
        return [flag for flag in self.check()["decisions"] if flag["condition"] == "custody:window"]

    def listed(self):
        return [row.subject for row in DecisionsStore(self.accounts.path).list_decisions() if "window" in row.subject]

    def test_hold_past_its_limit_raises_one_decision_and_stays_held(self):
        self.limit("max_minutes = 5\n")
        self.clock.now += 299
        self.assertEqual(self.overdue(), [])
        self.clock.now += 2
        (first,) = self.overdue()
        (second,) = self.overdue()
        self.assertEqual((first["issue"], first["at"]), (1, second["at"]))
        self.assertEqual(self.listed(), [f"#1 has held window for {301 / 60:g} minutes of a 5 minute budget"])
        self.assertEqual(self.line(), (1, [2, 3]))
        for issue in (1, 2, 3):
            self.custody(custody.release, issue)
        self.assertEqual(self.overdue(), [])
        self.assertEqual(self.listed(), [])

    def test_hold_limit_defaults_to_an_hour(self):
        self.limit()
        self.clock.now += 3599
        self.assertEqual(self.overdue(), [])
        self.clock.now += 2
        self.assertEqual([flag["issue"] for flag in self.overdue()], [1])

    def test_promoted_ticket_on_hold_or_closed_is_not_woken(self):
        self.custody(custody.release, 1)
        self.tracking.rows[1]["labels"] = [{"name": "later"}]
        self.check()
        self.assertNotIn("term_old_2", self.mailed())
        self.tracking.rows[1]["labels"] = []
        self.tracking.rows[1]["state"] = "closed"
        self.check()
        self.assertNotIn("term_old_2", self.mailed())
