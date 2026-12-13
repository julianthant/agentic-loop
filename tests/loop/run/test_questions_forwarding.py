from argparse import Namespace
from contextlib import redirect_stdout
from dataclasses import replace
from io import StringIO
from types import SimpleNamespace
from unittest.mock import patch

from fleet.cli import ask
from fleet.loop.mail.registration import register, registration
from fleet.orca import OrcaError
from fleet.loop.run.questions import mail_job
from fleet.store import DecisionsStore, open_project
from tests.loop.run.support import LoopCase, drain_relays, row


class QuestionForwardingTest(LoopCase):
    def test_mail_reaches_the_registered_tab_in_one_check_while_its_terminal_is_disconnected(self):
        self.open_lease(age=60)
        [lease] = self.leases()
        orca = self.orcas["mac"]
        orca.titles["term_operator"] = "Current turn"
        register(self.accounts, "term_operator")
        orca.inbox = [
            {"id": "msg_question", "type": "question", "body": "Which base?",
             "from_handle": lease.session.terminal},
            {"id": "msg_stop", "type": "escalation", "subject": "Worker stopped without reporting",
             "from_handle": "dispatch:ctx_stopped"},
        ]
        poll = mail_job(orca, self.accounts.path, self.logs.append, [self.project])
        with patch.object(orca, "terminal_alive", return_value=False):
            poll()
            drain_relays()

        forwards = [row for row in DecisionsStore(self.accounts.path).list_decisions()
                    if row.kind in {"question", "stop"}]
        self.assertEqual({row.message_id for row in forwards}, {"msg_question", "msg_stop"})
        self.assertTrue(all(row.forward_id for row in forwards))
        self.assertEqual([fields["to"] for name, fields in orca.calls if name == "send_mail"],
                         ["term_operator", "term_operator"])
        self.assertEqual(registration(self.accounts)["terminal"], "term_operator")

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

    def test_a_deleted_lease_settles_its_forwarded_question_whether_or_not_the_reply_is_recorded(self):
        for recorded in (False, True):
            with self.subTest(recorded=recorded):
                self.open_lease(age=60, issue=7 if recorded else 1)
                [lease] = [lease for lease in self.leases() if lease.issue == (7 if recorded else 1)]
                orca = self.orcas["mac"]
                orca.titles["term_operator"] = "Current turn"
                register(self.accounts, "term_operator")
                decisions = DecisionsStore(self.accounts.path)
                poll = mail_job(orca, self.accounts.path, self.logs.append, [self.project])
                question = f"msg_q{lease.issue}"
                with open_project(self.project.database) as store:
                    store.open_question(question, lease.session.dispatch)
                orca.inbox = [{"id": question, "type": "question", "body": "Which base?",
                               "from_handle": f"dispatch:{lease.session.dispatch}"}]
                poll()
                drain_relays()
                [forwarded] = decisions.list_decisions()
                self.assertIsNotNone(forwarded.forward_id)
                with open_project(self.project.database) as store:
                    store.delete_lease(lease.issue, lease.role)
                reply = {"id": f"msg_answer{lease.issue}", "type": "status", "thread_id": forwarded.forward_id, "body": "main"}
                if recorded:
                    with decisions._connect() as connection:
                        connection.execute("UPDATE decisions SET answer = 'main' WHERE message_id = ?", (question,))
                else:
                    orca.inbox = [reply]
                poll()
                drain_relays()
                self.assertEqual(decisions.list_decisions(), [])
                self.assertEqual(decisions.journaled(), [])
                with decisions._connect(write=False) as connection:
                    tombstones = {row[0] for row in connection.execute("SELECT id FROM superseded_questions")}
                self.assertIn(question, tombstones)
                self.assertEqual(reply["id"] in tombstones, not recorded)
                self.assertEqual(forwarded.forward_id in tombstones, recorded)
                line = next(line for line in self.logs if f"mail {question}: its sender is gone" in line)
                self.assertEqual(reply["id"] in line, not recorded)
                self.assertEqual(f"stored answer undeliverable (forward {forwarded.forward_id})" in line, recorded)
                self.assertNotIn("main", line)

    def test_a_replaced_workers_threaded_reply_in_the_inbox_is_relayed_once_even_when_the_inbox_read_failed_first(self):
        for unread in (False, True):
            with self.subTest(unread=unread):
                issue = 8 if unread else 9
                self.open_lease(age=60, issue=issue)
                lease = next(lease for lease in self.leases() if lease.issue == issue)
                orca = self.orcas["mac"]
                orca.titles["term_operator"] = "Current turn"
                register(self.accounts, "term_operator")
                decisions = DecisionsStore(self.accounts.path)
                poll = mail_job(orca, self.accounts.path, self.logs.append, [self.project])
                question = f"msg_q{issue}"
                with open_project(self.project.database) as store:
                    store.open_question(question, lease.session.dispatch)
                orca.inbox = [{"id": question, "type": "question", "body": "Which base?",
                               "from_handle": f"dispatch:{lease.session.dispatch}"}]
                poll()
                drain_relays()
                [forwarded] = decisions.list_decisions()
                with open_project(self.project.database) as store:
                    store.restart_session(lease, replace(lease.session, dispatch=f"ctx_new_{issue}",
                                                         terminal=f"term_new_{issue}"))
                orca.inbox = [{"id": f"msg_answer{issue}", "type": "status", "thread_id": forwarded.forward_id,
                               "body": "main"}]
                if unread:
                    with patch.object(orca, "read_mail", side_effect=OrcaError("down", code="timeout")):
                        poll()
                        drain_relays()
                    self.assertEqual([d.message_id for d in decisions.list_decisions()], [question])
                poll()
                drain_relays()
                self.assertEqual(decisions.list_decisions(), [])
                self.assertEqual([mail["message_id"] for name, mail in orca.calls if name == "reply"].count(question), 1)

    def test_ended_rounds_supersede_forwarded_questions_and_queued_mail(self):
        for issue in range(1, 7):
            self.open_lease(age=60, issue=issue)
        orca = self.orcas["mac"]
        orca.titles["term_operator"] = "Current turn"
        register(self.accounts, "term_operator")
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
        self.assertEqual(len([1 for name, _ in orca.calls if name == "send_mail"]), 3)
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
               "FLEET_ROLE": lease.role, "ORCA_TERMINAL_HANDLE": terminal, "FLEET_RUN": "run_fleet"}
        with (patch.dict("os.environ", env, clear=True), redirect_stdout(StringIO()),
              patch("fleet.cli.ask.Orca", return_value=SimpleNamespace(ask=emit))):
            self.assertEqual(ask.run(Namespace(sender=terminal, issue=lease.issue, question=["Which base?"])), 0)
        orca.inbox.append({"id": "orca_ask", "type": "question", "body": "Which route?",
                                "from_handle": f"dispatch:{lease.session.dispatch}",
                                "payload": {"dispatchId": lease.session.dispatch}})

        mail_job(orca, self.accounts.path, self.logs.append, [self.project])()

        with open_project(self.project.database) as store:
            answers = {row["id"]: row["answer"] for row in store._connection.execute("SELECT id, answer FROM questions")}
        self.assertEqual(answers, {"fleet_ask": None, "orca_ask": None})
        self.assertCountEqual([(mail["to"], mail["body"]) for name, mail in orca.calls if name == "send_mail"],
                              [("term_operator", "#1: Which base?"), ("term_operator", "Which route?")])
