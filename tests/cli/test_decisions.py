import json
from dataclasses import replace
from threading import Thread
from urllib.request import urlopen

from fleet.store import Decision, DecisionsStore, open_project
from fleet.tracking.api import Project, Tracking, make_server
from tests.cli.controls_support import REPO, ControlsCase
from tests.tracking.api.fakes import FakePoller


class DecisionsSettleTest(ControlsCase):
    def test_settle_removes_the_decision_and_prints_its_reason(self):
        store = DecisionsStore(self.accounts.path)
        store.add(Decision("msg_q1", "stuck", REPO, "Which base?", "Which base?", 100))
        code, out, error = self.fleet("decisions", "settle", "msg_q1", "--reason", "the ticket landed")
        self.assertEqual((code, error), (0, ""))
        result = json.loads(out)
        self.assertEqual((result["settled"], result["reason"]), ("msg_q1", "the ticket landed"))
        self.assertIn("settled by hand: the ticket landed", result["log"][0])
        self.assertEqual(store.list_decisions(), [])

    def test_an_unknown_decision_is_refused(self):
        code, out, error = self.fleet("decisions", "settle", "msg_none", "--reason", "x")
        self.assertEqual(code, 1)
        self.assertIn("no decision msg_none", error)
        self.assertEqual(out, "")

    def refuse(self, message):
        code, out, error = self.fleet("decisions", "settle", message, "--reason", "ruled on the issue")
        self.assertEqual((code, out), (1, ""))
        self.assertIn("fleet decisions answer", error)
        self.assertIn(message, error)

    def test_refusal_keeps_the_linked_question_actionable_and_its_reply_intact(self):
        self.assertEqual(self.fleet("start", "7")[0], 0)
        [lease] = self.leases()
        sender = lease.session.dispatch
        tracking = Tracking({REPO: Project(self.database)}, FakePoller(), accounts_database=self.accounts.path)
        server = self.enterContext(make_server(("127.0.0.1", 0), tracking))
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)

        def attention():
            with urlopen(f"http://127.0.0.1:{server.server_port}/api/issues?repo={REPO}&number=7", timeout=5) as response:
                return json.load(response)["data"]["attention"]

        mail = tracking.decisions
        with open_project(self.database) as store:
            for name in ("first", "second"):
                store.open_question(name, sender)
                mail.add(Decision(name, "question", sender, "Question", name + "?", 1, "forward-" + name))
            store.settle_hold(7, store.begin_link(7, "first"), True)
            before = attention()
            self.assertEqual(before["decisions"], [{"id": "first", "text": "first?"}, {"id": "second", "text": "second?"}])
            reply = {"id": "reply", "thread_id": "forward-first", "body": "Defer"}
            mail.journal(mail.read_request("read"), [reply])
            self.refuse("first")
            self.assertEqual(mail.journaled(), [reply])
            self.assertEqual(attention(), before)
            self.assertTrue(mail.receive("reply", thread="forward-first", answer="Defer"))
            self.refuse("first")
            self.assertEqual(attention()["delivery"], "relay")
            self.assertEqual(store.question_ids(lease), (set(), {"first", "second"}))
            self.assertEqual(store.question_holds(), {7: "coder"})
            self.assertEqual([(d.message_id, d.answer) for d in mail.list_decisions()],
                             [("first", "Defer"), ("second", None)])

    def test_without_a_known_owner_even_an_unforwarded_request_is_protected(self):
        mail = DecisionsStore(self.accounts.path)
        for kind in ("question", "stop"):
            message = Decision(kind, kind, "former-worker", "Question", "Proceed?", 1)
            mail.add(message)
            self.refuse(kind)
            self.assertIn(message, mail.list_decisions())

    def test_a_saved_answer_in_flight_to_a_successor_survives_repeated_settlement(self):
        self.assertEqual(self.fleet("start", "7")[0], 0)
        [lease] = self.leases()
        sender = lease.session.dispatch
        mail = DecisionsStore(self.accounts.path)
        message = Decision("first", "question", sender, "Base?", "Base?", 1, "forward", "Use main")
        mail.add(message)
        with open_project(self.database) as store:
            self.assertTrue(store.hold_answer("first", sender, "Use main"))
            successor = replace(lease.session, dispatch="successor", terminal="next")
            self.assertTrue(store.restart_session(lease, successor))
            delivery = store.take_late("first")
            self.assertIsNotNone(delivery)
            for _ in range(2):
                self.refuse("first")
                self.assertEqual(store.take_late("first"), delivery)
                self.assertEqual(store.late_answers(), [("first", 7, "coder", "Use main")])
                self.assertIn(message, mail.list_decisions())
