from argparse import Namespace
from contextlib import redirect_stdout
from dataclasses import replace
from io import StringIO
from types import SimpleNamespace
from unittest.mock import patch

from fleet.cli import ask
from fleet.loop.mail.registration import register
from fleet.loop.run.questions import mail_job
from fleet.store import DecisionsStore, open_project
from tests.loop.run.support import LoopCase, drain_relays, row


class QuestionForwardingTest(LoopCase):
    def test_fleet_wait_is_forwarded_after_registration_and_cleared_by_a_threaded_reply(self):
        self.open_lease(age=60)
        [lease] = self.leases()
        orca = self.orcas["mac"]
        decisions = DecisionsStore(self.accounts.path)
        poll = mail_job(orca, self.accounts.path, self.logs.append, [self.project])
        with open_project(self.project.database) as store:
            store.open_question("msg_q", lease.session.dispatch)
        orca.inbox = [{"id": "msg_q", "type": "question", "body": "Which base?",
                       "from_handle": f"dispatch:{lease.session.dispatch}"}]
        poll()
        drain_relays()
        [pending] = decisions.list_decisions()
        self.assertIsNone(pending.forward_id)

        orca.titles["term_operator"] = "Current turn"
        register(self.accounts, "term_operator")
        poll()
        drain_relays()
        [forwarded] = decisions.list_decisions()
        self.assertIsNotNone(forwarded.forward_id)
        orca.inbox = [{"id": "msg_answer", "type": "status", "thread_id": forwarded.forward_id, "body": "main"}]
        poll()
        drain_relays()
        self.assertEqual(decisions.list_decisions(), [])
        with open_project(self.project.database) as store:
            self.assertEqual(store.waiting_dispatches(), set())
        self.assertEqual([mail["body"] for name, mail in orca.calls if name == "send_mail"], ["Which base?"])
        self.assertEqual([mail["message_id"] for name, mail in orca.calls if name == "reply"], ["msg_q"])

    def test_ended_rounds_supersede_forwarded_questions_and_queued_mail(self):
        for issue, end in enumerate(("restart", "handback", "close"), start=1):
            self.open_lease(age=60, issue=issue)
        orca = self.orcas["mac"]
        orca.titles["term_operator"] = "Current turn"
        register(self.accounts, "term_operator")
        decisions = DecisionsStore(self.accounts.path)
        poll = mail_job(orca, self.accounts.path, self.logs.append, [self.project])
        leases = self.leases()
        messages = [{"id": f"msg_{lease.issue}", "type": "question", "body": "Which base?",
                     "from_handle": f"dispatch:{lease.session.dispatch}"} for lease in leases]
        with open_project(self.project.database) as store:
            for lease, message in zip(leases, messages):
                store.open_question(message["id"], lease.session.dispatch)
        orca.inbox = messages[:2]
        poll()
        drain_relays()
        self.assertEqual(len(decisions.list_decisions()), 2)

        with open_project(self.project.database) as store:
            first, second, third = leases
            store.restart_session(first, replace(first.session, dispatch="ctx_new", terminal="term_new"))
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
                              ["mail msg_1", "mail msg_2", "mail msg_3"])
        self.assertEqual(len([1 for name, _ in orca.calls if name == "send_mail"]), 2)
        with open_project(self.project.database) as store:
            self.assertEqual(store.waiting_dispatches(), set())

    def test_fleet_ask_and_orca_ask_each_forward_in_one_mail_check(self):
        self.tracking.rows = [row(status="In Progress")]
        self.open_lease(age=60)
        [lease] = self.leases()
        orca = self.orcas["mac"]
        terminal = lease.session.terminal
        orca.titles["term_operator"] = "Current turn"
        register(self.accounts, "term_operator")

        def emit(sender, question, run):
            self.assertEqual((sender, run), (terminal, "run_fleet"))
            orca.inbox.append({"id": "fleet_ask", "type": "question", "from_handle": terminal,
                               "subject": question, "body": question})
            return {"messageId": "fleet_ask"}

        env = {"FLEET_DB": str(self.project.database), "FLEET_DISPATCH_ID": lease.session.dispatch,
               "FLEET_RUN": "run_fleet"}
        with (patch.dict("os.environ", env, clear=True), redirect_stdout(StringIO()),
              patch("fleet.cli.ask.Orca", return_value=SimpleNamespace(ask=emit))):
            self.assertEqual(ask.run(Namespace(sender=terminal, issue=None, question=["Which base?"])), 0)
        orca.inbox.append({"id": "orca_ask", "type": "question", "body": "Which route?",
                                "from_handle": f"dispatch:{lease.session.dispatch}",
                                "payload": {"dispatchId": lease.session.dispatch}})

        mail_job(orca, self.accounts.path, self.logs.append, [self.project])()

        with open_project(self.project.database) as store:
            answers = {row["id"]: row["answer"] for row in store._connection.execute("SELECT id, answer FROM questions")}
        self.assertEqual(answers, {"fleet_ask": None, "orca_ask": None})
        self.assertCountEqual([(mail["to"], mail["body"]) for name, mail in orca.calls if name == "send_mail"],
                              [("term_operator", "Which base?"), ("term_operator", "Which route?")])
