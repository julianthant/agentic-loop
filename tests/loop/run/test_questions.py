import json
import time
from types import SimpleNamespace

from fleet.loop.run.questions import answer_leases
from fleet.store import Decision, DecisionsStore, open_project
from fleet.store.accounts import AccountKey, UsageReading, UsageWindow
from tests.loop.run.support import LoopCase, row
from tests.loop.run.test_harness import shown


class QuestionTest(LoopCase):
    def setUp(self):
        super().setUp()
        self.tracking.rows = [row(status="In Progress")]
        self.decisions = DecisionsStore(self.accounts.path)
        self.orca = self.orcas["mac"]

    def ask(self, sender="ctx_old_1", answer=None):
        self.decisions.add(Decision("msg_q", "question", sender, "#1: Merge?", "#1: Merge?", self.clock.now,
                                    forward_id="msg_fwd", answer=answer))

    def answers(self):
        with open_project(self.project.database) as store:
            return store.answers()

    def calls(self, method):
        return [fields for name, fields in self.orca.calls if name == method]

    def test_a_coder_waiting_on_its_question_is_neither_prompted_nor_restarted(self):
        self.open_lease(age=3 * 60 * 60)
        self.ask()
        for _ in range(2):
            self.check()
        self.assertEqual((self.calls("send_text"), self.calls("start_worker")), ([], []))
        [lease] = self.leases()
        self.assertEqual((lease.session.dispatch, lease.restarts), ("ctx_old_1", 0))

    def test_a_delivered_answer_refreshes_the_waiting_lease(self):
        self.open_lease(age=3 * 60 * 60)
        self.ask(answer="Yes, merge it.")
        self.check()
        [reply] = self.calls("reply")
        self.assertTrue(reply["body"].endswith("Yes, merge it."))
        [lease] = self.leases()
        self.assertLess(lease.age_seconds, 60)
        self.check()
        self.assertEqual((self.calls("start_worker"), self.leases()[0].restarts), ([], 0))

    def test_an_answer_for_an_ended_session_restarts_it_with_the_answer(self):
        self.open_lease(age=60)
        self.ask(answer="Yes, merge it.")
        self.orca.fail_next("reply", code="dispatch_inactive")
        self.check()
        self.assertEqual(self.answers(), {(1, "coder"): "Yes, merge it."})
        self.check()
        [start] = self.calls("start_worker")
        self.assertIn("Yes, merge it.", start["brief"])
        self.assertIn("fleet track", start["brief"])
        [lease] = self.leases()
        self.assertEqual((lease.restarts, lease.session.dispatch, self.answers()), (1, "ctx_1", {}))
        self.assertIn(("stop_worker", {"dispatch": "ctx_old_1", "terminal": "term_old_1"}), self.orca.calls)

    def test_a_question_that_arrives_as_the_harness_dies_keeps_the_coder_waiting(self):
        self.open_lease(age=60)
        self.orca.harness["ctx_old_1"] = shown(self.clock, verdict="exited")
        self.check()
        self.orca.inbox = [{"id": "msg_q", "type": "question", "subject": "#1: Merge?", "body": "#1: Merge?",
                            "from_handle": "dispatch:ctx_old_1", "thread_id": "msg_q",
                            "payload": json.dumps({"dispatchId": "ctx_old_1"})}]
        self.check()
        self.assertEqual(self.calls("start_worker"), [])
        [lease] = self.leases()
        self.assertEqual((lease.session.dispatch, lease.restarts), ("ctx_old_1", 0))

    def test_an_account_switch_waits_while_the_coder_has_a_listed_question(self):
        full = (UsageWindow("session", 100, time.time() + 3600),)
        self.accounts.record_pass({AccountKey("mac", "codex", "acct-mac"): UsageReading(time.time(), full),
                                   AccountKey("mac", "codex", "acct-mac-2"): UsageReading(time.time(), ())},
                                  now=time.time())
        self.open_lease(age=60)
        self.ask()
        self.check()
        self.assertEqual(self.calls("start_worker"), [])
        [lease] = self.leases()
        self.assertEqual((lease.session.account, lease.restarts), ("acct-mac", 0))

    def test_an_answer_reaches_its_lease_past_a_broken_project(self):
        self.open_lease(age=60)
        broken = SimpleNamespace(repository="example-org/broken", database=self.dir)
        logs = []
        self.assertTrue(answer_leases([broken, self.project], logs.append, "ctx_old_1", "Yes, merge it."))
        self.assertEqual(self.answers(), {(1, "coder"): "Yes, merge it."})
        self.assertFalse(answer_leases([broken], logs.append, "ctx_old_1", "Yes, merge it."))
        self.assertTrue(logs)
