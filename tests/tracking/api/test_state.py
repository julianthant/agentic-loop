from dataclasses import replace
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from fleet.config.project import ConfigError
from fleet.loop.mail.registration import register
from fleet.loop.run.questions import mail_job
from fleet.orca.fake import FakeOrca
from fleet.store import Decision, LeaseSession, open_project
from fleet.tracking.api.state import wait_fields

from . import test_api


class WaitFieldsTest(TestCase):
    def fields(self, blocked):
        found = wait_fields(SimpleNamespace(issue=1, state="coding", blocked=blocked, repository="team/project"))
        return [(ref["repository"], ref["number"]) for ref in found["waits_on"]], found["needs_person"]

    def test_a_reason_is_classified_as_the_loop_reads_it(self):
        dependency = ([("team/project", 2)], False)
        person = ([], True)
        neither = ([], False)
        for reason, expected in (
                ("Waiting on: issue:2 \u2014 rerun after merge", dependency),
                ("Waiting on: ticket:Team/Operator#2", ([("team/operator", 2)], False)),
                ("Waiting on: ticket:Team/Approval#2", ([("team/approval", 2)], False)),
                ("Waiting on: operator", person),
                ("Waiting on: ruling", person),
                ("Waiting on: approval for the release", person),
                ("Waiting on: please decide whether to deploy", person),
                ("Waiting on: issue:2. Ruling: use the first design", dependency),
                ("Waiting on: issue:2554. Ruling: wait", ([("team/project", 2554)], False)),
                ("Waiting on: ticket:2 then orchestrator approval", neither),
                ("Waiting on: issue:2; release approval for #3", neither),
                ("Waiting on: issue:2. Release approval for #2", dependency),
                ("Waiting on: custody. Release approval is required.", neither),
                ("Waiting on: custody. Please decide whether to deploy.", neither),
                ("Waiting on: custody.", neither),
                ("Waiting on: issue:2 and ticket:", neither),
                ("No operator access", neither),
                (None, neither)):
            with self.subTest(reason=reason):
                self.assertEqual(self.fields(reason), expected)


class OrchestratorStatusTest(TestCase):
    setUp = test_api.TrackingHTTPTest.setUp
    request = test_api.TrackingHTTPTest.request

    def test_loop_reports_missing_and_stale_registration(self):
        accounts = self.tracking.accounts
        orca = FakeOrca()
        poll = mail_job(orca, accounts.path, lambda _: None, [])

        def status():
            code, state = self.request("/api/loop")
            self.assertEqual(code, 200)
            return state["orchestrator_status"]

        self.assertEqual(status(), "no orchestrator registered")
        orca.titles["term_operator"] = "Current turn"
        register(accounts, "term_operator")
        poll()
        self.assertEqual(status(), "registered")
        del orca.titles["term_operator"]
        poll()
        self.assertEqual(status(), "no orchestrator registered")

    def test_one_waiting_question_names_the_asker_only_after_ten_minutes_without_a_forward(self):
        repo = "team/project"
        with open_project(self.tracking.project(repo).database) as store:
            store.open_lease(7, "coder", repository=repo, stage="Coding",
                             session=LeaseSession("ctx_asker", "term_asker", "local", "", "codex/model/high", "normal"))
            store.open_question("q", "ctx_asker")
        self.tracking.decisions.add(Decision("q", "question", "ctx_asker", "Which base?", "Which base?", 100))

        def entries(now):
            with patch("fleet.tracking.api.state.time", return_value=now):
                code, issues = self.request("/api/issues?repo=team%2Fproject")
                self.assertEqual(code, 200)
                [issue] = issues["data"]
                code, decisions = self.request("/api/decisions")
                self.assertEqual(code, 200)
                [decision] = decisions
                return issue["waiting"]["questions"], decision["subject"]

        plain = ([{"id": "q", "text": "Which base?"}], "Which base?")
        self.assertEqual(entries(700), plain)
        overdue = "Question from ctx_asker is still waiting to be forwarded. Which base?"
        self.assertEqual(entries(701), ([{"id": "q", "text": overdue}], overdue))
        self.assertEqual(entries(900), ([{"id": "q", "text": overdue}], overdue))
        self.tracking.decisions.mark_forwarded("q", "fwd")
        self.assertEqual(entries(901), plain)

    def test_a_stop_notice_is_flagged_overdue_like_a_question(self):
        self.tracking.decisions.add(Decision("s", "stop", "ctx_asker", "Stopped", "Stopped", 100))

        def subject(now):
            with patch("fleet.tracking.api.state.time", return_value=now):
                code, decisions = self.request("/api/decisions")
                self.assertEqual(code, 200)
                [decision] = decisions
                return decision["subject"]

        self.assertEqual(subject(700), "Stopped")
        self.assertEqual(subject(701), "Stop from ctx_asker is still waiting to be forwarded. Stopped")
        self.tracking.decisions.mark_forwarded("s", "fwd")
        self.assertEqual(subject(901), "Stopped")

    def test_restart_clears_the_old_question_from_waiting_before_mail_cleanup(self):
        repo = "team/project"
        with open_project(self.tracking.project(repo).database) as store:
            session = LeaseSession("ctx_asker", "term_asker", "local", "", "codex/model/high", "normal")
            store.open_lease(7, "coder", repository=repo, stage="Coding", session=session)
            store.open_question("old", session.dispatch)
            [lease] = store.list_leases()
            successor = replace(session, dispatch="ctx_next", terminal="term_next")
            store.restart_session(lease, successor)
            store.open_question("new", successor.dispatch)
        self.tracking.decisions.add(Decision("old", "question", session.dispatch, "Old question", "Old question", 1))
        self.assertEqual(self.tracking.waiting(repo), {
            7: {"questions": [{"id": "new", "text": None}], "question_hold": False},
        })


class TicketContractTest(TestCase):
    setUp = test_api.TrackingHTTPTest.setUp
    request = test_api.TrackingHTTPTest.request

    def serve(self, *, stale=(), parent_repository="team/project"):
        sources = self.poller.snapshot
        parent = {"number": 1, "state": "OPEN", "repository": {"nameWithOwner": parent_repository}}
        rows = {7: {"number": 7, "state": "open", "title": "One", "type": {"name": "Task"},
                    "body": "Summary:\n- One thing works.\n"},
                1: {"number": 1, "state": "open", "title": "All", "type": {"name": "Feature"}, "body": ""}}
        links = {"cards": [{"id": "card", "status": {"name": "Todo"}}], "sub_issues": [], "blocked_by": [],
                 "pull_requests": []}

        def snapshot(repository):
            sample = sources(repository)
            sample["issues"]["data"] = rows
            sample["issue_details"]["data"] = {7: links | {"parent": parent}, 1: links | {"parent": None}}
            for name in stale:
                sample[name]["stale"] = True
            return sample

        self.enterContext(patch.object(self.poller, "snapshot", snapshot))
        return self.enterContext(patch.object(self.poller, "issue", side_effect=AssertionError("no GitHub read")))

    def contracts(self):
        listed = self.request("/api/issues?repo=team/project")[1]["data"]
        return next(row for row in listed if row["number"] == 7), self.tracking.issue("team/project", 7)["data"]

    def test_list_and_individual_reads_return_the_same_contract_without_a_github_read(self):
        for repository in ("team/project", "team/other"):
            with self.subTest(parent=repository):
                live = self.serve(parent_repository=repository)
                with patch.object(self.tracking.cards, "usable", return_value=True):
                    listed, single = self.contracts()
                self.assertEqual(listed["contract"], single["contract"])
                self.assertEqual(single["contract"]["summary"], ["One thing works."])
                self.assertEqual(single["contract"]["parent"], {"status": "ok", "issue": f"{repository}#1"})
                self.assertIn("Gate", {item["field"] for item in single["contract"]["findings"]})
                self.assertEqual((listed["state"], listed["card"]["status"]), ("open", {"name": "Todo"}))
                live.assert_not_called()

    def test_stale_samples_are_inconclusive_on_both_reads(self):
        self.serve(stale=("issue_details",))
        with patch.object(self.tracking.cards, "usable", return_value=True):
            for row in self.contracts():
                self.assertEqual((row["contract"]["status"], row["contract"]["stale"]), ("inconclusive", ["issue_details"]))

    def test_unreadable_machine_tiers_do_not_break_the_issue_list(self):
        self.serve()
        with patch("fleet.tracking.api.ticket_contract.load_machine", side_effect=ConfigError("bad")):
            status, issues = self.request("/api/issues?repo=team/project")
        self.assertEqual(status, 200)
        self.assertIn("tiers", next(row for row in issues["data"] if row["number"] == 7)["contract"]["stale"])
