from dataclasses import replace
from unittest.mock import patch

from fleet.loop.decide import DEAD_AGE
from fleet.loop.run import custody_wake
from fleet.loop.run.backstop import PROGRESS_PROMPT
from fleet.store import custody, open_project
from tests.loop.run.support import LoopCase, row


class CustodyWakeTest(LoopCase):
    def setUp(self):
        super().setUp()
        self.tracking.rows = [row(issue, "In Progress") for issue in (1, 2, 3)]
        for issue in (1, 2, 3):
            self.open_lease(age=0, issue=issue)
        self.sessions = {lease.issue: lease.session for lease in self.leases()}
        for issue in (1, 2, 3):
            self.custody(custody.take, issue)

    def custody(self, action, issue):
        session = self.sessions[issue]
        with open_project(self.project.database, clock=self.clock) as store:
            action(store, "window", issue, dispatch=session.dispatch, terminal=session.terminal)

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
            custody_wake.wake(self.loop, self.project, store)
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
