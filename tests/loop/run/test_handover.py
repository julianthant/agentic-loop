from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event, Timer
from unittest.mock import patch

from fleet.loop.mail.registration import register
from fleet.loop.run import Project, questions
from fleet.loop.run.actions import Seat, launch_worker
from fleet.loop.run.questions import admit, mail_job, relay_late_answers
from fleet.orca import OrcaError
from fleet.store.accounts import AccountsStoreError
from fleet.store import Decision, DecisionsStore, LeaseSession, StoreError, open_project
from tests.loop.run.support import MACHINE, ROUTE, STALLED, AskerCase, drain_relays
from tests.loop.run.test_isolation import question, reply, until

OTHER = "example-org/other-app"


class HandoverTest(AskerCase):
    def setUp(self):
        super().setUp()
        self.orca.titles["term_orchestrator"] = "Operator session"
        register(self.accounts, "term_orchestrator")
        self.poll = mail_job(self.orca, self.accounts.path, self.logs.append, [self.project])

    def replied(self):
        return [call["message_id"] for call in self.calls("reply")]

    def other(self, *, answer=None):
        other = Project(OTHER, self.dir, self.dir / "other.sqlite3", "main", {"mac": "/checkouts/mac"})
        with open_project(other.database) as store:
            store.open_lease(5, "coder", repository=OTHER, stage="Coding",
                             session=LeaseSession("ctx_other", "term_other", "mac", "acct-mac", ROUTE, "normal"))
            if answer:
                store.hold_answer("msg_o", "ctx_other", answer)
            [lease] = store.list_leases()
            store.restart_session(lease, replace(lease.session, dispatch="ctx_other_new", terminal="term_other_new"))
        return other

    def other_lease(self, other):
        with open_project(other.database) as store:
            [lease] = store.list_leases()
        return lease

    def other_questions(self, other):
        with open_project(other.database) as store:
            return {row["id"]: row["dispatch"] for row in store._connection.execute("SELECT id, dispatch FROM questions")}

    def park_first_project(self):
        return self.park_on(questions, "open_project", lambda path, *rest, **_: path == self.project.database)

    def test_a_lease_free_planners_question_and_failed_report_are_forwarded(self):
        planner = launch_worker(
            self.orca, self.accounts, MACHINE, Seat("mac", "acct-mac", ROUTE, "normal"),
            run="run_fleet", worktree=str(self.project.root), brief="Plan the ticket.",
            title="planner", request="fleet:example-org/example-app#1:planner",
        )
        self.orca.inbox = [
            question("msg_plan", f"dispatch:{planner.dispatch}"),
            {"id": "msg_plan_failed", "type": "worker_done", "from_handle": planner.terminal,
             "payload": {"outcome": "failed"}, "body": "The draft could not be saved."},
        ]
        self.poll()
        drain_relays()

        self.assertNotIn(planner.dispatch, {lease.session.dispatch for lease in self.leases()})
        self.assertEqual({row.message_id: row.kind for row in self.decisions.list_decisions()},
                         {"msg_plan": "question", "msg_plan_failed": "failed report"})
        self.assertEqual(len(self.calls("send_mail")), 2)
        self.assertEqual(self.decisions.journaled(), [])

    def test_an_intake_failure_still_relays_a_durable_answer(self):
        self.ask(self.second.session.dispatch, "msg_b", answer="Rebase first.")
        self.orca.fail_next("read_mail")
        self.poll()
        drain_relays()
        self.assertEqual(self.replied(), ["msg_b"])
        self.assertEqual(self.decisions.list_decisions(), [])

    def test_a_parked_inbox_read_does_not_block_a_replay_and_another_askers_wake(self):
        self.orca.inbox = [question("msg_a", self.first.session.terminal)]
        calls = []

        def first_read(**fields):
            calls.append(fields)
            return len(calls) == 1

        parked, release = self.park("read_mail", first_read)
        with ThreadPoolExecutor(2) as executor:
            poll = executor.submit(self.poll)
            try:
                self.assertTrue(parked.wait(5))
                wake = executor.submit(self.admit, self.second)
                self.assertEqual(wake.result(timeout=5), ("ran", ["ctx_old_2"]))
                self.assertEqual(self.admit(self.first), (None, []))
            finally:
                release.set()
            poll.result(timeout=5)

    def test_a_delayed_publisher_cannot_reopen_a_question_after_the_replayed_batch_finishes(self):
        self.orca.inbox = [question("msg_b", self.second.session.terminal)]
        held = []

        def first_publication(store, request, messages):
            if held or not any(row["id"] == "msg_b" for row in messages):
                return False
            held.append(request)
            return True

        parked, release = self.park_on(DecisionsStore, "journal", first_publication)
        with ThreadPoolExecutor(2) as executor:
            delayed = executor.submit(self.admit, self.first)
            try:
                self.assertTrue(parked.wait(5))
                executor.submit(self.poll).result(timeout=5)
                drain_relays()
                [sent] = self.calls("send_mail")
                self.orca.inbox = [reply("reply_b", self.orca.sent[sent["request"]], "Rebase first.")]
                executor.submit(self.poll).result(timeout=5)
                drain_relays()
                self.assertEqual(self.replied(), ["msg_b"])
                _, current = self.leases()
                self.assertEqual(self.admit(current), ("ran", ["ctx_old_2"]))
            finally:
                release.set()
            delayed.result(timeout=5)
        self.poll()
        drain_relays()
        self.assertEqual(self.decisions.list_decisions(), [])
        self.assertEqual(self.replied(), ["msg_b"])
        self.assertEqual(len(self.calls("send_mail")), 1)

    def test_recovery_cannot_carry_one_answer_past_another_provisional_question(self):
        with open_project(self.project.database) as store:
            store.hold_answer("msg_answered", self.first.session.dispatch, "Rebase first.")
            store.open_question("ask:other", self.first.session.dispatch)
        ran = []
        admit(self.orca, self.accounts.path, self.logs.append, [self.project], self.project, self.first,
              ran.append, recovery=True)
        self.assertEqual(ran, [])

    def test_a_question_read_after_the_targeted_poll_stops_the_wake(self):
        claim = questions._claim
        parked, release = self.park_on(DecisionsStore, "journal", lambda *args, **_: "msg_a" in repr(args[1:]))
        with ThreadPoolExecutor(1) as executor:
            def read_then_claim(*args):
                self.orca.inbox = [question("msg_a", self.first.session.terminal)]
                executor.submit(self.poll)
                self.assertTrue(parked.wait(5))
                Timer(0.2, release.set).start()
                return claim(*args)

            with patch.object(questions, "_claim", read_then_claim):
                self.assertEqual(self.admit(self.first), (None, []))

    def test_a_question_moving_between_stores_during_the_final_check_stops_the_wake(self):
        claim, armed = questions._claim, []
        terminal = self.first.session.terminal

        def claim_then_journal(*args):
            result = claim(*args)
            request = self.decisions.read_request("fleet:mail:read:test")
            self.decisions.journal(request, [question("msg_a", terminal)])
            armed.append(True)
            return result

        def moving(original):
            def read(store, *args):
                rows = original(store, *args)
                if armed:
                    armed.clear()
                    store.receive("msg_a", Decision("msg_a", "question", terminal, "#1: Merge?", "Merge?", 0))
                return rows
            return read

        for name in ("list_decisions", "journaled"):
            self.enterContext(patch.object(DecisionsStore, name, moving(getattr(DecisionsStore, name))))
        with patch.object(questions, "_claim", claim_then_journal):
            self.assertEqual(self.admit(self.first), (None, []))

    def test_an_escalation_journaled_after_the_claim_stops_the_wake(self):
        claim = questions._claim
        terminal = self.first.session.terminal

        def claim_then_journal(*args):
            result = claim(*args)
            request = self.decisions.read_request("fleet:mail:read:test")
            self.decisions.journal(request, [{**question("msg_e", terminal), "type": "escalation"}])
            return result

        with patch.object(questions, "_claim", claim_then_journal):
            self.assertEqual(self.admit(self.first), (None, []))

    def test_a_parked_project_does_not_hold_superseding_another_projects_old_terminal_question(self):
        other = self.other()
        with open_project(other.database) as store, store.question_admission():
            store._connection.execute("DELETE FROM question_seats")
        self.orca.inbox = [question("msg_o", "term_other")]
        parked, release = self.park_first_project()
        projects = [self.project, other]
        with ThreadPoolExecutor(2) as executor:
            executor.submit(mail_job(self.orca, self.accounts.path, self.logs.append, projects))
            self.assertTrue(parked.wait(5))
            self.assertTrue(until(lambda: any(line.endswith("mail msg_o: superseded") for line in self.logs)))
            wake = executor.submit(admit, self.orca, self.accounts.path, self.logs.append, projects, other,
                                   self.other_lease(other), lambda current: "ran")
            self.assertEqual(wake.result(timeout=5), "ran")
            self.assertEqual(self.other_questions(other), {})
            release.set()

    def test_a_parked_project_does_not_hold_another_projects_late_answer(self):
        other = self.other(answer="Go ahead.")
        parked, release = self.park_first_project()
        with ThreadPoolExecutor(1) as executor:
            executor.submit(relay_late_answers, [self.project, other], self.orcas, self.logs.append,
                            self.accounts.path)
            self.assertTrue(parked.wait(5))
            self.assertTrue(until(lambda: self.sent_to() == ["term_other_new"]))
            release.set()

    def test_a_poll_resumed_from_a_stale_journal_snapshot_does_not_reopen_a_finished_question(self):
        self.orca.inbox = [question("msg_b", self.second.session.terminal)]
        original, snapshots, resume = DecisionsStore.journaled, [], Event()
        self.addCleanup(resume.set)
        taken = Event()

        def snapshot(store):
            rows = original(store)
            if not snapshots:
                snapshots.append(rows)
                taken.set()
                resume.wait(STALLED)
            return rows

        self.enterContext(patch.object(DecisionsStore, "journaled", snapshot))
        with ThreadPoolExecutor(1) as executor:
            stale = executor.submit(self.poll)
            self.assertTrue(taken.wait(5))
            self.poll()
            drain_relays(held=1)
            [sent] = self.calls("send_mail")
            self.orca.inbox = [reply("reply_b", self.orca.sent[sent["request"]], "Rebase first.")]
            self.poll()
            drain_relays(held=1)
            self.assertEqual((self.replied(), self.decisions.list_decisions()), (["msg_b"], []))
            resume.set()
            stale.result(timeout=5)
        drain_relays()
        self.assertEqual((self.replied(), self.decisions.list_decisions()), (["msg_b"], []))
        self.assertEqual(len(self.calls("send_mail")), 1)
        self.assertEqual(self.questions(), {})

    def test_an_answer_a_launch_consumed_is_not_replayed_after_a_lost_decision_settlement(self):
        self.ask(self.first.session.dispatch, "msg_1", answer="Yes, merge it.")
        self.orca.fail_next("reply", code="dispatch_inactive")
        resolve = DecisionsStore.resolve
        with patch.object(DecisionsStore, "resolve", side_effect=AccountsStoreError("database is locked")):
            self.poll()
            drain_relays()
        self.assertEqual(self.questions(), {"msg_1": "ctx_old_1"})
        [lease, _] = self.leases()
        with open_project(self.project.database) as store:
            self.assertEqual(store.freeze_brief(lease, "fleet:launch:1"), [("msg_1", "Yes, merge it.")])
            store.bind_launch("fleet:launch:1", "ctx_new_1")
            store.restart_session(lease, replace(lease.session, dispatch="ctx_new_1", terminal="term_new_1"))
        self.assertEqual(self.questions(), {})
        self.orca.fail_next("reply", code="dispatch_inactive")
        with patch.object(DecisionsStore, "resolve", resolve):
            self.poll()
            drain_relays()
        self.relay_late()
        self.assertEqual((self.questions(), self.sent_to(), self.decisions.list_decisions()), ({}, [], []))

    def test_a_closed_question_does_not_reopen_its_wait(self):
        with open_project(self.project.database) as store:
            store.open_question("msg_1", self.first.session.dispatch)
            store.question_delivered("msg_1", self.first.session.dispatch)
            self.assertTrue(store.open_question("msg_1", self.first.session.dispatch))
            self.assertEqual(store.waiting_dispatches(), set())
        self.assertEqual(self.questions(), {})

    def test_a_stop_after_the_late_claim_still_sends_the_answer(self):
        self.late()
        with open_project(self.project.database) as store:
            self.assertEqual(store.take_late("msg_1")[:2], ("ctx_new_1", "term_new_1"))
        self.relay_late()
        self.assertEqual(self.delivered(), {("term_new_1", "fleet:mail:late:msg_1:ctx_new_1")})
        self.assertEqual(self.questions(), {})

    def test_late_answers_wake_the_exact_terminal_in_both_launch_modes(self):
        for lease, dispatch in zip((self.first, self.second), ("ctx_new_1", "launch-new-2"), strict=True):
            with open_project(self.project.database) as store:
                store.hold_answer(f"msg_{lease.issue}", lease.session.dispatch, "Proceed.")
                store.restart_session(lease, replace(lease.session, dispatch=dispatch, terminal=f"term_new_{lease.issue}"))
        self.relay_late()
        self.assertEqual(set(self.orca.woken.values()), {"term_new_1", "term_new_2"})
        self.assertEqual(self.questions(), {})

    def test_a_lost_send_response_retries_the_same_delivery(self):
        self.late()
        original, lost = self.orca.send_mail, []

        def lost_response(**fields):
            receipt = original(**fields)
            if not lost:
                lost.append(receipt)
                raise OrcaError("send_mail timed out")
            return receipt

        with patch.object(self.orca, "send_mail", lost_response):
            self.relay_late()
            self.assertEqual(self.questions(), {"msg_1": "ctx_old_1"})
            [successor, _] = self.leases()
            with open_project(self.project.database) as store, self.assertRaisesRegex(StoreError, "unsettled"):
                store.freeze_brief(successor, "fleet:launch:1")
            self.relay_late()
        first, retried = self.calls("send_mail")
        self.assertEqual(first, retried)
        self.assertEqual(self.delivered(), {("term_new_1", "fleet:mail:late:msg_1:ctx_new_1")})
        self.assertEqual(self.questions(), {})

    def test_a_transfer_during_the_late_send_cannot_choose_a_second_destination(self):
        self.late()
        parked, release = self.park("send_mail", lambda **fields: fields["to"] == "term_new_1")
        with ThreadPoolExecutor(1) as executor:
            sending = executor.submit(self.relay_late)
            self.assertTrue(parked.wait(5))
            [successor, _] = self.leases()
            with open_project(self.project.database) as store:
                store.restart_session(successor, replace(successor.session, dispatch="ctx_newer_1",
                                                         terminal="term_newer_1"))
            release.set()
            sending.result(timeout=10)
        self.relay_late()
        self.assertEqual(self.sent_to(), ["term_new_1"])
        self.assertEqual(self.questions(), {})

    def test_a_launch_waits_until_the_late_send_settles(self):
        self.late()
        parked, release = self.park("send_mail", lambda **fields: fields["to"] == "term_new_1")
        with ThreadPoolExecutor(1) as executor:
            sending = executor.submit(self.relay_late)
            self.assertTrue(parked.wait(5))
            [successor, _] = self.leases()
            try:
                with open_project(self.project.database) as store, self.assertRaisesRegex(StoreError, "unsettled"):
                    store.freeze_brief(successor, "fleet:launch:1")
            finally:
                release.set()
            sending.result(timeout=10)
        self.relay_late()
        self.assertEqual(self.sent_to(), ["term_new_1"])
        [successor, _] = self.leases()
        with open_project(self.project.database) as store:
            self.assertEqual(store.freeze_brief(successor, "fleet:launch:1"), [])
            store.bind_launch("fleet:launch:1", "ctx_launch")
            store.restart_session(successor, replace(successor.session, dispatch="ctx_launch", terminal="term_launch"))
        self.assertEqual(self.questions(), {})
