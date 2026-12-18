from dataclasses import replace

from fleet.loop.run.questions import mail_job
from fleet.store import DecisionsStore, open_project
from tests.loop.run.support import LoopCase, drain_relays


class QuestionSupersedeTest(LoopCase):
    def test_ended_rounds_supersede_listed_questions_and_queued_mail(self):
        for issue in range(1, 7):
            self.open_lease(age=60, issue=issue)
        orca = self.orcas["mac"]
        decisions = DecisionsStore(self.accounts.path)
        poll = mail_job(orca, self.accounts.path, self.logs.append, [self.project])
        leases = self.leases()
        messages = [{"id": f"msg_{lease.issue}", "type": "question", "body": "Which base?",
                     "from_handle": f"dispatch:{lease.session.dispatch}" if lease.issue <= 3 else lease.session.terminal}
                    for lease in leases]
        with open_project(self.project.database) as store:
            for lease, message in zip(leases[:4], messages):
                store.open_question(message["id"], message["from_handle"])
        orca.inbox = [messages[0], messages[1], messages[3]]
        poll()
        drain_relays()
        self.assertEqual(len(decisions.list_decisions()), 3)

        with open_project(self.project.database) as store:
            first, second, third, same_terminal, moved, closed = leases
            store.restart_session(first, replace(first.session, dispatch="ctx_new", terminal="term_new"))
            store.restart_session(same_terminal, replace(same_terminal.session, dispatch="ctx_new_4"))
            store.restart_session(moved, replace(moved.session, dispatch="ctx_new_5", terminal="term_new_5"))
            store.delete_lease(closed.issue, closed.role)
            store.complete_round(second.repository, second.issue, dispatch=second.session.dispatch,
                                 terminal=second.session.terminal, branch="task/second",
                                 worktree="/checkout", blocked="Waiting on: issue:1")
            store.delete_lease(third.issue, third.role)
        orca.inbox = messages
        poll()
        drain_relays()

        self.assertEqual(decisions.list_decisions(), [])
        self.assertEqual(decisions.journaled(), [])
        self.assertCountEqual([line.split(":")[-2].strip() for line in self.logs if line.endswith(": superseded")],
                              [f"mail msg_{issue}" for issue in range(1, 7)])
        self.assertEqual([1 for name, _ in orca.calls if name == "send_mail"], [])
        with open_project(self.project.database) as store:
            self.assertEqual(store.waiting_dispatches(), set())
