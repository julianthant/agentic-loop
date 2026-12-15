import io
import json
import os
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from fleet.cli import main
from fleet.config.project import ConfigError
from fleet.loop.mail.registration import register
from fleet.loop.run.questions import mail_job
from fleet.orca.fake import FakeOrca
from fleet.store import Decision, LeaseSession, open_project
from fleet.tracking.api.state import wait_fields
from tests.test_ticket_contract import BODY, FEATURE, REPO, found, link, ticket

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


class TicketAuditCommandTest(TestCase):
    setUp = test_api.TrackingHTTPTest.setUp
    request = test_api.TrackingHTTPTest.request

    def serve(self, *rows, other=(), stale=(), pulls=None):
        sources = self.poller.snapshot
        self.poller.cached_comments = lambda repository, number: []
        linked = ("parent", "blocked_by", "pull_requests")

        def snapshot(repository):
            sample = sources(repository)
            held = {row["number"]: row for row in ((FEATURE, *rows) if repository == REPO else other)}
            sample["issues"]["data"] = {number: {key: value for key, value in row.items() if key not in (*linked, "card")}
                                        for number, row in held.items()}
            sample["issue_details"]["data"] = {
                number: {"parent": row.get("parent"), "blocked_by": row.get("blocked_by", []), "sub_issues": [],
                         "pull_requests": row.get("pull_requests", []),
                         "cards": [{"id": f"card{number}"} | row["card"]] if row.get("card") else []}
                for number, row in held.items()}
            sample["pulls"]["data"] = pulls or {}
            for name, source in stale:
                if name == repository:
                    sample[source]["stale"] = True
            return sample

        for target, name, value in ((self.poller, "snapshot", snapshot), (self.tracking.cards, "usable", lambda *_: True)):
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def audit(self):
        out, err = io.StringIO(), io.StringIO()
        with (patch.dict(os.environ, {"FLEET_API_URL": self.url}), redirect_stdout(out), redirect_stderr(err)):
            os.environ.pop("FLEET_API_TOKEN", None)
            code = main(["ticket", "--audit", "--project", "project"])
        self.assertEqual(code, 0, err.getvalue())
        report = json.loads(out.getvalue())
        entries = {entry["issue"]: entry for entry in report["active"] + report["history"]}
        status, listed = self.request(f"/api/issues?repo={REPO}")
        self.assertEqual(status, 200)
        for row in listed["data"]:
            status, single = self.request(f"/api/issues?repo={REPO}&number={row['number']}")
            self.assertEqual(status, 200)
            self.assertEqual(single["data"]["contract"], row["contract"])
            entry = entries[f"{REPO}#{row['number']}"]
            self.assertEqual({key: entry[key] for key in row["contract"]}, row["contract"])
        return report, entries

    def test_the_command_classifies_records_parents_fields_drift_history_and_protection(self):
        standalone = BODY.replace("Parent: #1", "Parent: none\nStandalone: approved - one repair")
        self.serve(
            ticket(), ticket(number=10, type={"name": "Bug"}), ticket(number=11, type=None),
            ticket(number=12, type=None, parent=None, body="Summary:\n- Work.\nOutcome: Done.\nMilestone: First cut\nRecord: coordination"),
            ticket(number=13, parent=None, body=standalone), ticket(number=14, parent=None),
            ticket(number=15, parent=link(30, "CLOSED")), ticket(number=16, parent=link(7)),
            ticket(number=17, parent=link(1, repository="else/where")), ticket(number=18, parent=link(4, repository="team/other")),
            ticket(number=19, card=None, milestone=None, labels=[{"name": "tier:hard"}, {"name": "kind:backend"}],
                   body=BODY.replace("src/reports/", "the code").replace("Gate: none\n", "")),
            ticket(number=20, body=BODY.replace("Blocked by: none", "Blocked by: #21, #7"),
                   blocked_by=[link(7), link(21, "CLOSED")]),
            ticket(number=21, state="closed", body="Old notes"), ticket(number=22, labels=ticket()["labels"] + [{"name": "held"}]),
            other=(FEATURE | {"number": 4},))
        with open_project(self.tracking.project(REPO).database) as store:
            store.open_lease(7, "coder", repository=REPO, stage="Coding",
                             session=LeaseSession("ctx", "term", "local", "", "codex/model/high", "normal"))
        report, entries = self.audit()
        by_number = {int(name.split("#")[1]): entry for name, entry in entries.items()}
        self.assertEqual({number: by_number[number]["record"] for number in (1, 7, 10, 11, 12, 13)}, {
            1: "feature", 7: "task", 10: "bug", 11: "unclassified", 12: "coordination", 13: "standalone"})
        self.assertEqual({number: by_number[number]["parent"]["status"] for number in range(14, 19)}, {
            14: "missing", 15: "closed", 16: "wrong-type", 17: "unknown", 18: "ok"})
        self.assertEqual(by_number[17]["parent"]["issue"], "else/where#1")
        self.assertEqual(found(by_number[19]), {("Gate", "missing"), ("Owned paths", "invalid"), ("Milestone", "missing"),
                                                ("Card", "missing"), ("Tier", "drift")})
        self.assertIn(("Parent", "drift"), found(by_number[18]))
        self.assertEqual(by_number[20]["blockers"], {"active": [f"{REPO}#7"], "closed": [f"{REPO}#21"]})
        self.assertEqual((by_number[20]["status"], by_number[7]["status"]), ("clear", "clear"))
        self.assertEqual([entry["issue"] for entry in report["history"]], [f"{REPO}#21"])
        self.assertEqual(report["in_use"], [f"{REPO}#7", f"{REPO}#22"])
        self.assertIn(f"{REPO}#19", report["needs_review"])
        self.assertNotIn(f"{REPO}#7", report["needs_review"])

    def test_an_unreadable_reference_is_a_finding_and_leaves_its_siblings_readable(self):
        huge = "#" + "9" * 5000
        self.serve(ticket(), ticket(number=8, body=BODY.replace("Parent: #1", f"Parent: {huge}")),
                   ticket(number=9, body=BODY.replace("Blocked by: none", f"Blocked by: {huge}")))
        _, entries = self.audit()
        self.assertEqual(entries[f"{REPO}#7"]["findings"], [])
        for number, field in ((8, "Parent"), (9, "Blocked by")):
            [finding] = entries[f"{REPO}#{number}"]["findings"]
            self.assertEqual((finding["field"], finding["code"]), (field, "invalid"))
            self.assertLess(len(finding["message"]), 200)

    def test_a_stale_blocker_state_never_settles_drift(self):
        for state in ("open", "closed"):
            with self.subTest(state=state):
                self.serve(ticket(body=BODY.replace("Blocked by: none", "Blocked by: team/other#2, #40")),
                           other=({"number": 2, "state": state, "type": {"name": "Task"}},), stale=(("team/other", "issues"),))
                report, entries = self.audit()
                entry = entries[f"{REPO}#7"]
                self.assertEqual((entry["status"], entry["stale"]), ("inconclusive", ["blocked_by"]))
                self.assertEqual({item["message"].split()[4].rstrip(","): (item["scope"], item["conclusive"])
                                  for item in entry["findings"]},
                                 {"team/other#2": ("active", False), f"{REPO}#40": ("active", True)})
                self.assertEqual(report["inconclusive"], [f"{REPO}#7"])

    def test_a_stale_closed_pull_request_keeps_the_open_link_protected(self):
        pull = link(50) | {"url": "https://example.test/50"}
        cached = {50: {"number": 50, "state": "closed", "merged_at": None}}
        self.serve(ticket(pull_requests=[pull]), pulls=cached, stale=((REPO, "pulls"),))
        report, entries = self.audit()
        entry = entries[f"{REPO}#7"]
        self.assertEqual((entry["protected"], entry["status"], entry["stale"]), (["pull request"], "inconclusive", ["pulls"]))
        self.assertEqual(report["in_use"], [f"{REPO}#7"])
        self.assertEqual(self.request(f"/api/issues?repo={REPO}&number=7")[1]["data"]["pull_request"], cached[50])

    def test_a_stale_pull_request_sample_that_agrees_changes_nothing(self):
        self.serve(ticket(pull_requests=[link(50)]), ticket(number=8), pulls={50: {"number": 50, "state": "open"}},
                   stale=((REPO, "pulls"),))
        _, entries = self.audit()
        self.assertEqual([(entries[f"{REPO}#{n}"]["protected"], entries[f"{REPO}#{n}"]["status"]) for n in (7, 8)],
                         [(["pull request"], "clear"), ([], "clear")])

    def test_a_fresh_closed_pull_request_no_longer_protects_unless_another_is_open(self):
        self.serve(ticket(pull_requests=[link(50)]), ticket(number=8, pull_requests=[link(50), link(51)]), pulls={50: {"number": 50, "state": "closed"}})
        _, entries = self.audit()
        self.assertEqual([(entries[f"{REPO}#{n}"]["protected"], entries[f"{REPO}#{n}"]["status"]) for n in (7, 8)],
                         [([], "clear"), (["pull request"], "clear")])
