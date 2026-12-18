import re
from pathlib import Path
from unittest import TestCase

from fleet.ticket_contract import acceptance_items, audit_report, audit_ticket

REPO = "team/project"
TIERS = {"normal": ["codex/a/medium"], "hard": ["codex/b/high"], "top": ["claude/c/high"]}
BODY = """Summary:
- Reports can be saved.
- Saved files open in a spreadsheet.

Outcome: People can keep a copy of a report.
Stop when: the pushed head is handed back.
Owned paths: src/reports/, `tests/reports/**`
Branch: `task/reports/save`
Checks: task CI
Milestone: First cut
Parent: #1
Blocked by: none
Acceptance:
- [ ] A report downloads. (seam: report API)

Skills: tdd
Tier: normal
Kind: backend
Gate: none
"""
FEATURE = {"number": 1, "state": "open", "type": {"name": "Feature"}, "body": "Summary:\n- Reports.\n"}


def link(number, state="OPEN", repository=REPO):
    return {"number": number, "state": state, "repository": {"nameWithOwner": repository}}


def ticket(**changes):
    return {"number": 7, "title": "reports / save", "state": "open", "type": {"name": "Task"}, "body": BODY,
            "author_association": "OWNER", "labels": [{"name": "tier:normal"}, {"name": "kind:backend"}],
            "milestone": {"title": "First cut", "state": "open"}, "parent": link(1), "blocked_by": [],
            "card": {"status": {"name": "Todo"}, "stage": None}, "leases": [], "round": None,
            "pull_request": None} | changes


def audit(row=None, rows=(FEATURE,), tiers=TIERS, stale=(), rows_stale=False):
    known = {(REPO, item["number"]): item for item in rows}
    return audit_ticket(row or ticket(), REPO, lambda ref: (known.get(ref), rows_stale), tiers, stale)


def found(result):
    return {(item["field"], item["code"]) for item in result["findings"]}


def body(old, new):
    assert old in BODY
    return ticket(body=BODY.replace(old, new))


class RecordTest(TestCase):
    def test_a_complete_ticket_has_no_findings(self):
        self.assertEqual(audit(), {
            "record": "task", "type": "Task", "status": "clear", "stale": [], "protected": [],
            "summary": ["Reports can be saved.", "Saved files open in a spreadsheet."],
            "parent": {"status": "ok", "issue": "team/project#1"},
            "blockers": {"active": [], "closed": []}, "findings": [],
        })

    def test_records_are_named_from_the_tracked_type_and_explicit_lines(self):
        standalone = BODY.replace("Parent: #1", "Parent: none\nStandalone: approved - one repair")
        coordination = "Summary:\n- Work.\nOutcome: Done.\nMilestone: First cut\nRecord: coordination\n"
        for changes, record in (
                ({}, "task"), ({"type": {"name": "Bug"}}, "bug"), ({"type": {"name": "Feature"}}, "feature"),
                ({"type": None}, "unclassified"), ({"type": {"name": "Epic"}}, "unclassified"),
                ({"type": None, "body": coordination, "parent": None}, "coordination"),
                ({"body": standalone, "parent": None}, "standalone"),
                ({"body": standalone, "parent": None, "author_association": "NONE"}, "task")):
            with self.subTest(changes=changes):
                result = audit(ticket(**changes))
                self.assertEqual(result["record"], record)
                self.assertEqual(("Type", "unclassified") in found(result), record == "unclassified")
                if record in ("coordination", "standalone"):
                    self.assertEqual(result["findings"], [])

    def test_standalone_needs_a_trusted_approval_and_no_parent(self):
        text = BODY.replace("Parent: #1", "Standalone: approved - one repair")
        self.assertIn(("Standalone", "untrusted"),
                      found(audit(ticket(body=text, parent=None, author_association="NONE"))))
        self.assertIn(("Standalone", "invalid"),
                      found(audit(ticket(body=text.replace("approved - one repair", "please"), parent=None))))
        self.assertIn(("Standalone", "drift"), found(audit(ticket(body=text))))

    def test_coordination_on_a_type_the_loop_starts_is_reported(self):
        self.assertIn(("Type", "wrong-type"), found(audit(body("Parent: #1", "Parent: #1\nRecord: coordination"))))
        self.assertIn(("Record", "invalid"), found(audit(body("Parent: #1", "Parent: #1\nRecord: umbrella"))))


class ParentTest(TestCase):
    def test_missing_closed_wrong_type_and_unknown_parents_are_separate(self):
        closed, task = FEATURE | {"state": "closed"}, FEATURE | {"type": {"name": "Task"}}
        coordination = FEATURE | {"type": None, "body": "Record: coordination"}
        for parent, rows, status in (
                (None, (FEATURE,), "missing"), (link(1), (closed,), "closed"), (link(1, "CLOSED"), (), "closed"),
                (link(1), (task,), "wrong-type"), (link(1), (), "unknown"), (link(1), (coordination,), "ok"),
                (link(1, "CLOSED"), (FEATURE,), "ok")):
            with self.subTest(parent=parent, rows=rows):
                result = audit(ticket(parent=parent), rows)
                self.assertEqual(result["parent"]["status"], status)
                if status != "ok":
                    self.assertIn(("Parent", status), found(result))

    def test_parents_keep_their_repository(self):
        row = ticket(body=BODY.replace("Parent: #1", "Parent: Other/Plans#1"), parent=link(1, repository="other/plans"))
        result = audit(row)
        self.assertEqual(result["parent"], {"status": "unknown", "issue": "other/plans#1"})
        self.assertNotIn(("Parent", "drift"), found(result))
        self.assertIn(("Parent", "drift"), found(audit(ticket(parent=link(1, repository="other/plans")))))

    def test_a_feature_needs_no_parent_or_worker_fields(self):
        text = "Summary:\n- Reports.\n\nOutcome: Reports work.\nMilestone: First cut\n"
        result = audit(ticket(type={"name": "Feature"}, body=text, parent=None, labels=[]))
        self.assertEqual((result["parent"], result["findings"]), ({"status": "none", "issue": None}, []))


class FieldsTest(TestCase):
    def test_each_missing_field_is_named(self):
        for line, field in (("Outcome: People can keep a copy of a report.\n", "Outcome"),
                            ("Stop when: the pushed head is handed back.\n", "Stop when"),
                            ("Owned paths: src/reports/, `tests/reports/**`\n", "Owned paths"),
                            ("Branch: `task/reports/save`\n", "Branch"), ("Checks: task CI\n", "Checks"),
                            ("Milestone: First cut\n", "Milestone"), ("Skills: tdd\n", "Skills"),
                            ("Tier: normal\n", "Tier"), ("Kind: backend\n", "Kind"), ("Gate: none\n", "Gate"),
                            ("Acceptance:\n- [ ] A report downloads. (seam: report API)\n", "Acceptance"),
                            ("Summary:\n- Reports can be saved.\n- Saved files open in a spreadsheet.\n", "Summary")):
            with self.subTest(field=field):
                result = audit(body(line, ""))
                self.assertIn((field, "missing"), found(result))
                self.assertEqual((result["status"], {item["field"] for item in result["findings"]}), ("review", {field}))

    def test_present_fields_are_checked_with_the_publishing_rules(self):
        for old, new, field, code in (
                ("- Saved files open in a spreadsheet.", "- Two.\n- Three.\n- Four.", "Summary", "invalid"),
                ("Summary:\n- Reports can be saved.\n- Saved files open in a spreadsheet.", "Summary: prose", "Summary",
                 "invalid"),
                ("src/reports/, `tests/reports/**`", "the report code", "Owned paths", "invalid"),
                ("src/reports/, `tests/reports/**`", "../outside", "Owned paths", "invalid"),
                ("`task/reports/save`", "`fix/reports`", "Branch", "invalid"),
                ("- [ ] A report downloads. (seam: report API)", "A report downloads.", "Acceptance", "invalid"),
                ("Gate: none", "Gate:", "Gate", "empty"), ("Gate: none", "Gate: none\nGate: copy proof", "Gate", "repeated"),
                ("Outcome: People", "Outcome: Again\nOutcome: People", "Outcome", "repeated"),
                ("Parent: #1", "Parent: the plan", "Parent", "invalid"),
                ("Blocked by: none", "Blocked by: #2 after it lands", "Blocked by", "invalid"),
                ("Tier: normal", "Tier: easy", "Tier", "invalid"), ("Tier: normal", "tier: normal", "Tier", "invalid"),
                ("Tier: normal", "Tier: normal\nTier: hard", "Tier", "repeated"),
                ("Tier: normal", "Tier: top", "Tier", "invalid"), ("Kind: backend", "Kind: docs", "Kind", "invalid")):
            with self.subTest(new=new):
                result = audit(body(old, new))
                self.assertIn((field, code), found(result))
                self.assertEqual({item["field"] for item in result["findings"]}, {field})

    def test_an_empty_checkbox_is_not_an_item(self):
        item = "- [ ] A report downloads. (seam: report API)"
        for empty in ("- [ ]", "- [x]", "* [X] ", "1. [ ]", f"{item}\n- [ ]"):
            with self.subTest(empty=empty):
                self.assertEqual(found(audit(body(item, empty))), {("Acceptance", "invalid")})
        result = audit(body("- Saved files open in a spreadsheet.", "- [ ]"))
        self.assertEqual((found(result), result["summary"]), ({("Summary", "invalid")}, ["Reports can be saved."]))
        self.assertEqual(acceptance_items("Acceptance:\n- [ ]\n- [x] Done."), ["[ ]", "Done."])

    def test_milestone_card_and_labels_are_compared_with_the_body(self):
        for changes, expected in (
                ({"milestone": None}, {("Milestone", "missing")}),
                ({"milestone": {"title": "First cut", "state": "closed"}}, {("Milestone", "closed")}),
                ({"milestone": {"title": "Second cut", "state": "open"}}, {("Milestone", "drift")}),
                ({"card": None}, {("Card", "missing")}),
                ({"labels": [{"name": "tier:hard"}, {"name": "kind:backend"}]}, {("Tier", "drift")}),
                ({"labels": [{"name": "tier:normal"}]}, {("Kind", "drift")})):
            with self.subTest(changes=changes):
                self.assertEqual(found(audit(ticket(**changes))), expected)

    def test_a_ui_ticket_on_a_tier_without_a_claude_route_is_flagged(self):
        row = ticket(body=BODY.replace("Kind: backend", "Kind: ui"), labels=[{"name": "tier:normal"}, {"name": "kind:ui"}])
        result = audit(row)
        self.assertEqual(found(result), {("Kind", "invalid")})
        self.assertIn("tier 'normal' has none; tiers with one: none", result["findings"][0]["message"])
        self.assertEqual(found(audit(row, tiers=TIERS | {"normal": ["claude/a/low"]})), set())

    def test_unreadable_tiers_leave_the_route_inconclusive(self):
        result = audit(tiers=None)
        self.assertEqual((result["status"], result["stale"], result["findings"]), ("inconclusive", ["tiers"], []))


class LinksTest(TestCase):
    def test_closed_blockers_are_history_and_open_ones_are_active(self):
        row = ticket(body=BODY.replace("Blocked by: none", "Blocked by: #2, other/plans#3"),
                     blocked_by=[link(2, "CLOSED"), link(3, repository="other/plans")])
        result = audit(row)
        self.assertEqual(result["blockers"], {"active": ["other/plans#3"], "closed": ["team/project#2"]})
        self.assertEqual(result["findings"], [])

    def test_blocker_drift_is_reported_in_both_directions(self):
        unlinked = audit(body("Blocked by: none", "Blocked by: #2"))
        unnamed = audit(ticket(blocked_by=[link(2)]))
        for result in (unlinked, unnamed):
            [finding] = result["findings"]
            self.assertEqual((finding["field"], finding["code"], finding["scope"]), ("Blocked by", "drift", "active"))
            self.assertIn("team/project#2", finding["message"])

    def test_drift_on_a_closed_blocker_is_history(self):
        closed = {"number": 2, "state": "closed", "type": {"name": "Task"}}
        for result in (audit(body("Blocked by: none", "Blocked by: #2"), (FEATURE, closed)),
                       audit(ticket(blocked_by=[link(2, "CLOSED")]))):
            [finding] = result["findings"]
            self.assertEqual((finding["scope"], result["status"]), ("history", "clear"))

    def test_a_closed_record_holds_only_history(self):
        result = audit(ticket(state="closed", body="Old notes", parent=None, card=None, labels=[]))
        self.assertEqual(result["status"], "history")
        self.assertEqual({item["scope"] for item in result["findings"]}, {"history"})


class ProtectionTest(TestCase):
    def test_work_in_use_is_flagged(self):
        for changes, reason in (({"leases": [{"role": "coder"}]}, "lease:coder"), ({"round": {"state": "landing"}}, "round:landing"),
                                ({"pull_request": {"state": "OPEN"}}, "pull request"),
                                ({"pull_request": {"state": "open"}}, "pull request"),
                                ({"waiting": {"questions": [{"id": "q"}], "question_hold": False}}, "question"),
                                ({"card": {"stage": {"name": "Needs you"}}}, "hold")):
            with self.subTest(reason=reason):
                self.assertEqual(audit(ticket(**changes))["protected"], [reason])
        for name in ("held", "later"):
            self.assertEqual(audit(ticket(labels=ticket()["labels"] + [{"name": name}]))["protected"], ["hold"])
        self.assertEqual(audit(ticket(pull_request={"state": "MERGED"}))["protected"], [])


class StaleTest(TestCase):
    def test_stale_inputs_are_inconclusive(self):
        for name in ("issues", "issue_details"):
            self.assertEqual(audit(stale=(name,))["status"], "inconclusive")
        result = audit(ticket(card=None, body=BODY.replace("Gate: none\n", "")), stale=("issue_details",))
        self.assertEqual({item["field"]: item["conclusive"] for item in result["findings"]}, {"Card": False, "Gate": True})

    def test_unread_details_make_no_claim_about_links_or_the_card(self):
        row = {key: value for key, value in ticket(card=None).items() if key not in ("parent", "blocked_by")}
        result = audit(row)
        self.assertEqual((result["status"], result["stale"], result["findings"]),
                         ("inconclusive", ["issue_details"], []))
        self.assertEqual(result["parent"], {"status": "unknown", "issue": None})

    def test_stale_blockers_and_parent_samples_are_inconclusive(self):
        self.assertEqual(audit(ticket(blocked_by_stale=True))["stale"], ["blocked_by"])
        result = audit(rows=(), rows_stale=True)
        self.assertEqual((result["stale"], result["status"]), (["parent"], "inconclusive"))
        self.assertEqual([item["conclusive"] for item in result["findings"]], [False])


class ReportTest(TestCase):
    def test_the_report_compares_active_records_with_the_queue_and_separates_history(self):
        rows = [ticket(number=9, state="closed", html_url="https://example.test/9"), ticket(), ticket(number=8, card=None),
                ticket(number=6, card=None, leases=[{"role": "coder"}])]
        report = audit_report(REPO, {"stale": False, "age_seconds": 2, "error": None,
                                     "data": [row | {"contract": audit(row)} for row in rows]})
        self.assertEqual([row["issue"] for row in report["active"]], [f"team/project#{n}" for n in (6, 7, 8)])
        self.assertEqual([row["issue"] for row in report["history"]], ["team/project#9"])
        self.assertEqual(report["needs_review"], ["team/project#6", "team/project#8"])
        self.assertEqual(report["in_use"], ["team/project#6"])
        self.assertEqual(report["queue"], {"no card": {"review": 2}, "Todo": {"clear": 1}})
        self.assertEqual(report["records"], {"task": 3})
        self.assertEqual(report["active"][1]["queue"], {"status": "Todo", "stage": None})


class DocumentedBriefTest(TestCase):
    def test_every_documented_brief_is_complete(self):
        text = (Path(__file__).parents[1] / "docs/tickets.md").read_text(encoding="utf-8")
        briefs = dict(re.findall(r"^### (.+?)\n.*?^```text\n# [^\n]+\n(.*?)^```$", text, re.M | re.S))
        self.assertEqual(len(briefs), 5)
        types = {"Feature": "Feature", "Coordination": None, "Automatic Bug": "Bug"}
        for name, brief in briefs.items():
            with self.subTest(brief=name):
                child = re.search(r"^Parent: #1$", brief, re.M)
                kind = types.get(name, "Task")
                route = re.findall(r"^(Tier|Kind): (.+)$", brief, re.M)
                blockers = re.search(r"^Blocked by: #(\d+)$", brief, re.M)
                row = ticket(body=brief, type={"name": kind} if kind else None, parent=link(1) if child else None,
                             labels=[{"name": f"{label.lower()}:{value}"} for label, value in route],
                             milestone={"title": re.search(r"^Milestone: (.+)$", brief, re.M)[1], "state": "open"},
                             blocked_by=[link(int(blockers[1]))] if blockers else [])
                self.assertEqual(audit(row)["findings"], [])
