from dataclasses import replace
from types import SimpleNamespace
from unittest import TestCase

from fleet.cli.release import write_card as release_write
from fleet.github.cards import CardFieldError, CardWriter, CardWriteError
from fleet.store import Decision, LeaseSession, open_project
from fleet.tracking.poller.quota import PollUnavailable
from tests.tracking.api import test_api

LEASES = "/api/leases?repo=team/project&number=7"
CARDS = "/api/cards?repo=team/project&number=7"
SESSION = {key: f"sample-{key}" for key in ("dispatch", "terminal", "host", "account", "route", "tier")}
OWNER = {"dispatch": "sample-dispatch", "terminal": "sample-terminal"}
HOLD = {"field": "stage", "value": "Needs you"}


class QuestionHoldTest(TestCase):
    setUp = test_api.TrackingHTTPTest.setUp
    request = test_api.TrackingHTTPTest.request

    def open_lease(self):
        status, _ = self.request(LEASES, {"role": "coder", "action": "open", "stage": "Coding", "session": SESSION})
        self.assertEqual(status, 200)

    def store(self):
        return open_project(self.tracking.project("team/project").database)

    def holds(self):
        with self.store() as store:
            return {issue: store.hold(issue)["question"] for issue in store.question_holds()}

    def ask(self, question="msg_1"):
        with self.store() as store:
            self.assertTrue(store.open_question(question, OWNER["dispatch"]))

    def deliver(self, question="msg_1"):
        with self.store() as store:
            store.question_delivered(question, OWNER["dispatch"])

    def track(self, **owner):
        session = {"role": "coder", **OWNER, **owner}
        stage = self.request(CARDS, {"field": "stage", "value": "Coding", "owner": session})[0]
        if stage != 200:
            return stage, None
        return stage, self.request(CARDS, {"field": "step", "value": "Back to work", "owner": session})[0]

    def reject_next_write(self):
        def writer(*args):
            self.tracking.card_writer = lambda *more: self.card_writes.append(more)
            raise CardFieldError("rejected")
        self.tracking.card_writer = writer

    def questions(self):
        with self.store() as store:
            return {row["id"]: (row["issue"], row["role"], row["dispatch"])
                    for row in store._connection.execute("SELECT * FROM questions")}

    def test_a_remote_ask_registers_its_wait_atomically_and_finishes_only_its_own_receipt(self):
        self.open_lease()
        ask = {"role": "coder", "action": "ask", **OWNER, "question": "ask:one"}
        self.assertEqual(self.request(LEASES, ask | {"terminal": "other"})[0], 409)
        self.assertEqual(self.request(LEASES, ask | {"question": "msg_9"})[0], 400)
        self.assertEqual(self.questions(), {})
        self.assertEqual(self.request(LEASES, ask), (200, {"question": "ask:one", "open": True}))
        self.assertEqual(self.questions(), {"ask:one": (7, "coder", "sample-dispatch")})
        asked = ask | {"action": "asked", "sent": "msg_1"}
        self.assertEqual(self.request(LEASES, asked | {"dispatch": "other"})[0], 409)
        self.assertEqual(self.request(LEASES, asked | {"role": "reviewer"})[0], 409)
        self.assertEqual(self.questions(), {"ask:one": (7, "coder", "sample-dispatch")})
        self.assertEqual(self.request(LEASES, asked)[0], 200)
        self.assertEqual(self.questions(), {"msg_1": (7, "coder", "sample-dispatch")})
        self.request(LEASES, ask | {"question": "ask:two"})
        self.assertEqual(self.request(LEASES, ask | {"question": "ask:two", "action": "asked", "sent": None})[0], 200)
        self.assertEqual(set(self.questions()), {"msg_1"})
        self.request(LEASES, {"role": "coder", "action": "delete", **OWNER})
        self.assertEqual(self.request(LEASES, ask | {"question": "ask:three"})[0], 409)

    def test_a_live_answer_clears_the_hold_only_after_the_askers_stage_and_step_land(self):
        self.open_lease()
        self.assertEqual(self.request(CARDS, HOLD | {"question": "msg_1"})[0], 404)
        self.ask()
        self.assertEqual(self.request(CARDS, HOLD | {"question": "msg_1"})[0], 200)
        writes = len(self.card_writes)
        self.assertEqual(self.track(), (409, None))
        self.assertEqual(len(self.card_writes), writes)
        self.assertEqual(self.request(CARDS, {"field": "step", "value": "Waiting for the operator"})[0], 200)
        self.deliver()
        self.assertEqual(self.track(terminal="someone-else"), (409, None))
        self.assertEqual(self.request(CARDS, {"field": "stage", "value": "Coding",
                                              "owner": {"role": "coder", **OWNER}})[0], 200)
        self.reject_next_write()
        self.assertEqual(self.request(CARDS, {"field": "step", "value": "Back", "owner": {"role": "coder", **OWNER}})[0],
                         400)
        self.assertEqual(self.holds(), {7: "msg_1"})
        self.assertEqual(self.track(), (200, 200))
        self.assertEqual(self.holds(), {})
        self.assertEqual(self.card_writes[-2:], [("card", "stage", "Coding"), ("card", "step", "Back to work")])

    def test_only_the_owners_landed_step_write_records_its_park(self):
        self.open_lease()
        owner = {"role": "coder", **OWNER}
        park = {"field": "step", "value": "Waiting on: operator"}
        self.reject_next_write()
        self.assertEqual(self.request(CARDS, park | {"owner": owner})[0], 400)
        self.assertEqual(self.request(CARDS, park)[0], 200)
        self.assertNotIn("step", self.harness())
        self.assertEqual(self.request(CARDS, park | {"owner": owner})[0], 200)
        step = self.harness()["step"]
        self.assertEqual(step["text"], "Waiting on: operator")
        self.request(CARDS, {"field": "step", "value": "Elsewhere", "owner": owner | {"terminal": "someone-else"}})
        self.assertEqual(self.harness()["step"], step)
        self.assertEqual(self.request(CARDS, {"field": "step", "value": None, "owner": owner})[0], 200)
        self.assertNotEqual(self.harness()["step"]["id"], step["id"])
        self.assertIsNone(self.harness()["step"]["text"])

    def harness(self):
        with self.store() as store:
            return store.list_leases()[0].harness or {}

    def test_a_successor_that_receives_the_answer_clears_the_hold_and_its_predecessor_cannot(self):
        self.open_lease()
        self.ask()
        self.request(CARDS, HOLD | {"question": "msg_1"})
        with self.store() as store:
            [old] = store.list_leases()
            store.hold_answer("msg_1", OWNER["dispatch"], "Merge.")
            store.freeze_brief(old, "launch")
            store.bind_launch("launch", "next-dispatch")
            store.restart_session(old, replace(old.session, dispatch="next-dispatch", terminal="next-terminal"))
        self.assertEqual(self.track(), (409, None))
        self.assertEqual(self.track(dispatch="next-dispatch", terminal="next-terminal"), (200, 200))
        self.assertEqual(self.holds(), {})

    def test_an_operator_hold_replaces_the_link_only_once_its_write_lands(self):
        self.open_lease()
        self.ask()
        self.ask("msg_2")
        self.request(CARDS, HOLD | {"question": "msg_1"})
        self.reject_next_write()
        self.assertEqual(self.request(CARDS, HOLD | {"question": "msg_2"})[0], 400)
        self.assertEqual(self.holds(), {7: "msg_1"})
        self.reject_next_write()
        self.assertEqual(self.request(CARDS, HOLD)[0], 400)
        self.assertEqual(self.holds(), {7: "msg_1"})
        self.assertEqual(self.request(CARDS, HOLD)[0], 200)
        self.assertEqual(self.holds(), {})
        self.deliver()
        self.assertEqual(self.track(), (409, None))

    def test_the_forwarded_message_id_links_the_original_question(self):
        self.open_lease()
        self.ask("msg_original")
        self.tracking.decisions.add(Decision("msg_original", "question", "sample-terminal", "Question", "Merge?", 1.0))
        self.tracking.decisions.mark_forwarded("msg_original", "msg_forward")
        self.assertEqual(self.request(CARDS, HOLD | {"question": "msg_forward"})[0], 200)
        self.assertEqual(self.holds(), {7: "msg_original"})

    def test_a_release_write_is_fenced_against_a_claim_at_the_write(self):
        self.open_lease()
        tracking = SimpleNamespace(url=self.url, token=None)
        with self.store() as store:
            [lease] = store.list_leases()
            target = {"role": "coder", "session": {key: getattr(lease.session, key) for key in SESSION}}
            store.begin_release(7, "op", "Waiting", [target], "claim old mac route tag")
        snapshot = self.poller.snapshot

        def agent(text):
            def read(repository):
                sources = snapshot(repository)
                sources["issue_details"]["data"][7]["cards"][0]["agent"] = {"text": text}
                return sources
            self.poller.snapshot = read

        agent("claim old mac route tag")
        self.assertFalse(release_write(tracking, "team/project", 7, "step", "Waiting", "op"))
        self.assertEqual(self.request(CARDS, {"field": "step", "value": "x", "release": "other"})[0], 409)
        writes = len(self.card_writes)
        agent("claim new mac route tag")
        self.assertTrue(release_write(tracking, "team/project", 7, "status", "Todo", "op"))
        self.poller.snapshot = snapshot
        fresh = LeaseSession("fresh", "fresh-pane", "host", "account", "route", "normal")
        with self.store() as store:
            store.delete_lease(7, "coder")
            store.open_lease(7, "coder", repository="team/project", stage="Coding", session=fresh)
        self.assertTrue(release_write(tracking, "team/project", 7, "status", "Todo", "op"))
        self.assertEqual(len(self.card_writes), writes)

    def test_link_owner_and_release_fields_are_validated(self):
        for body in (HOLD | {"question": ""}, {"field": "stage", "value": "Coding", "question": "msg_1"},
                     {"field": "status", "value": "x", "owner": {"role": "coder", **OWNER}},
                     HOLD | {"owner": {"role": "coder", **OWNER}},
                     {"field": "stage", "value": "Coding", "owner": OWNER},
                     HOLD | {"question": "msg_1", "owner": {"role": "coder", **OWNER}},
                     {"field": "step", "value": "x", "release": ""}):
            with self.subTest(body=body):
                self.assertEqual(self.request(CARDS, body)[0], 400)

    def fail_source_once(self):
        def writer(*args):
            self.tracking.card_writer = lambda *more: self.card_writes.append(more)
            raise CardWriteError("GitHub did not confirm the card operation")
        self.tracking.card_writer = writer

    def test_an_uncertain_hold_write_keeps_the_previous_owner_and_blocks_restore_until_repeated(self):
        self.open_lease()
        self.ask()
        self.ask("msg_2")
        self.request(CARDS, HOLD | {"question": "msg_1"})
        self.fail_source_once()
        self.assertGreaterEqual(self.request(CARDS, HOLD | {"question": "msg_2"})[0], 500)
        self.assertEqual(self.holds(), {7: "msg_1"})
        self.deliver()
        self.assertEqual(self.track(), (409, None))
        self.assertEqual(self.request(CARDS, HOLD | {"question": "msg_2"})[0], 200)
        self.assertEqual(self.holds(), {7: "msg_2"})
        self.fail_source_once()
        self.assertGreaterEqual(self.request(CARDS, HOLD)[0], 500)
        self.assertEqual(self.track(), (409, None))
        self.assertEqual(self.request(CARDS, HOLD)[0], 200)
        self.assertEqual(self.holds(), {})

    def test_a_pending_receipt_belongs_only_to_its_exact_session(self):
        self.open_lease()
        ask = {"role": "coder", "action": "ask", **OWNER, "question": "ask:one"}
        self.assertEqual(self.request(LEASES, ask)[1]["open"], True)
        self.assertEqual(self.request(LEASES, ask)[1]["open"], True)
        asked = ask | {"action": "asked", "sent": "msg_1"}
        self.assertEqual(self.request(LEASES, asked | {"terminal": "other"})[0], 409)
        self.assertIn("ask:one", self.questions())
        with self.store() as store:
            store.open_question("ask:theirs", OWNER["dispatch"])
        self.assertEqual(self.request(LEASES, ask | {"question": "ask:theirs"})[0], 409)

    def test_a_failed_link_write_can_be_repeated_after_its_question_is_delivered(self):
        self.open_lease()
        self.ask()
        self.fail_source_once()
        self.assertGreaterEqual(self.request(CARDS, HOLD | {"question": "msg_1"})[0], 500)
        self.deliver()
        self.assertEqual(self.track(), (409, None))
        self.ask("msg_2")
        self.reject_next_write()
        self.assertEqual(self.request(CARDS, HOLD | {"question": "msg_2"})[0], 400)
        self.assertEqual(self.request(CARDS, HOLD | {"question": "msg_1"})[0], 200)
        self.assertEqual(self.holds(), {7: "msg_1"})
        self.assertEqual(self.track(), (200, 200))
        self.assertEqual(self.holds(), {})

    def test_a_pending_ask_id_is_not_a_sent_id(self):
        self.open_lease()
        ask = {"role": "coder", "action": "ask", **OWNER, "question": "ask:one"}
        self.request(LEASES, ask)
        self.assertEqual(self.request(LEASES, ask | {"action": "asked", "sent": "ask:one"})[0], 400)
        self.assertIn("ask:one", self.questions())

    def github_writer(self, *, read=None, mutate=None):
        def read_field(item_id, field_name):
            if read is not None:
                raise read
            field = {"id": "field", "dataType": "SINGLE_SELECT", "options": [{"id": "opt", "name": "Needs you"}]}
            node = {"id": item_id, "isArchived": False, "project": {"id": "project", "field": field}, "current": None}
            return SimpleNamespace(status=200, data={"data": {"node": node}})

        def mutate_field(query, variables):
            if mutate is not None:
                raise mutate
            self.card_writes.append(("card", "stage", "Needs you"))
            name = "updateProjectV2ItemFieldValue"
            return SimpleNamespace(status=200, data={"data": {name: {"projectV2Item": {"id": "card"}}}})

        self.tracking.card_writer = CardWriter(read_field, mutate_field)

    def owner_and_ops(self):
        with self.store() as store:
            hold = store.hold(7)
            return (None if hold is None else hold["question"]), len(store.hold_operations(7))

    def test_a_card_failure_before_any_mutation_is_a_no_op_and_after_it_stays_unsettled(self):
        self.open_lease()
        self.ask()
        self.ask("msg_2")
        self.request(CARDS, HOLD | {"question": "msg_1"})
        for failure in (CardWriteError("no read"), PollUnavailable("quota"), OSError("transport")):
            with self.subTest(failure=type(failure).__name__):
                self.github_writer(read=failure)
                self.assertGreaterEqual(self.request(CARDS, HOLD | {"question": "msg_2"})[0], 500)
                self.assertGreaterEqual(self.request(CARDS, HOLD)[0], 500)
                self.assertEqual(self.owner_and_ops(), ("msg_1", 0))
        self.github_writer(mutate=OSError("reply lost"))
        self.assertGreaterEqual(self.request(CARDS, HOLD | {"question": "msg_2"})[0], 500)
        self.assertEqual(self.owner_and_ops(), ("msg_1", 1))
        with self.store() as store:
            self.assertEqual(store.question_holds(), {7: "coder"})
        self.github_writer()
        self.assertEqual(self.request(CARDS, HOLD | {"question": "msg_2"})[0], 200)
        self.assertEqual(self.owner_and_ops(), ("msg_2", 0))

    def test_every_case_of_needs_you_takes_the_hold_path(self):
        self.open_lease()
        lower = {"field": "stage", "value": "needs you"}
        session = {"role": "coder", **OWNER}
        self.assertEqual(self.request(CARDS, lower | {"owner": session})[0], 400)
        self.assertEqual(self.card_writes, [])
        self.assertEqual(self.request(CARDS, lower)[0], 200)
        self.assertEqual(self.card_writes[-1], ("card", "stage", "Needs you"))
        self.assertEqual(self.holds(), {})

    def test_a_fresh_issue_read_is_only_for_one_issue(self):
        sources = self.poller.snapshot("team/project")
        self.poller.issue = lambda repo, number, *, caller: (sources["issues"]["data"][7], sources["issue_details"]["data"][7])
        self.assertEqual(self.request("/api/issues?repo=team/project&number=7&fresh=1")[0], 200)
        for query in ("number=7&fresh=0", "fresh=1"):
            with self.subTest(query=query):
                self.assertEqual(self.request(f"/api/issues?repo=team/project&{query}")[0], 400)
