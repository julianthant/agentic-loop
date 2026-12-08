from dataclasses import replace
from unittest.mock import patch

from fleet.loop.decide import DEAD_AGE
from fleet.loop.run import custody_wake, questions
from fleet.loop.run.backstop import PROGRESS_PROMPT
from fleet.loop.run.inputs import read_ticket
from fleet.store import custody, open_project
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

    def replace_session(self, issue):
        lease = next(lease for lease in self.leases() if lease.issue == issue)
        with open_project(self.project.database, clock=self.clock) as store:
            store.restart_session(lease, replace(lease.session, dispatch="ctx_new", terminal="term_new"))

    def scheduled_mail(self):
        jobs = []
        with patch.object(self.loop.jobs, "submit", lambda key, work: jobs.append(work)), \
                open_project(self.project.database, clock=self.clock) as store:
            tickets = {ticket.issue: ticket for ticket, _ in
                       (read_ticket(row, self.loop.machine["tiers"]) for row in self.tracking.rows)}
            custody_wake.wake(self.loop, self.project, store, tickets, self.clock.now)
        return jobs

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
        self.replace_session(2)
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
        self.replace_session(3)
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
        self.replace_session(1)
        self.check()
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

    def test_exited_promoted_coder_restarts_even_while_queued_for_another_resource(self):
        self.custody(custody.take, 1, "copy")
        self.custody(custody.take, 2, "copy")
        old = self.sessions[2]
        orca = self.orcas["mac"]
        orca.harness[old.dispatch] = shown(self.clock, verdict="exited")
        self.check()
        self.assertEqual(orca.workers, [])

        self.custody(custody.release, 1)
        self.check()
        (worker,) = orca.workers
        replacement = next(lease for lease in self.leases() if lease.issue == 2)
        self.assertEqual(replacement.session.dispatch, worker["dispatchId"])
        self.assertNotEqual(replacement.session.dispatch, old.dispatch)
        self.check()
        self.assertEqual(self.mailed(), [replacement.session.terminal])
        with open_project(self.project.database) as store:
            self.assertEqual(custody.listing(store, "window")["holder"]["issue"], 2)
            self.assertEqual([row["issue"] for row in custody.listing(store, "copy")["queue"]], [2])

    def test_promoted_ticket_on_hold_or_closed_is_not_woken(self):
        self.custody(custody.release, 1)
        self.tracking.rows[1]["labels"] = [{"name": "later"}]
        self.check()
        self.assertNotIn("term_old_2", self.mailed())
        self.tracking.rows[1]["labels"] = []
        self.tracking.rows[1]["state"] = "closed"
        self.check()
        self.assertNotIn("term_old_2", self.mailed())
