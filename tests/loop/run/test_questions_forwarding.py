from argparse import Namespace
from contextlib import redirect_stdout
from io import StringIO
from types import SimpleNamespace
from unittest.mock import patch

from fleet.cli import ask
from fleet.loop.mail.registration import register
from fleet.loop.run.questions import mail_job
from fleet.store import open_project
from tests.loop.run.support import LoopCase, row


class QuestionForwardingTest(LoopCase):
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
