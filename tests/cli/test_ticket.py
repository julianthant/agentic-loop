import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from fleet.cli import main
from fleet.github.client import GitHub
from fleet.loop.run.inputs import read_ticket, unknown_tier
from tests.github.fake import FakeGh
from tests.loop.run.support import row

BODY = """# area / slice: one complete ticket

Outcome: the slice works.
Stop when: merged with green CI.
Owned paths: src/**
Branch: `task/area/slice`
Checks: the check command
Skills: tdd
Kind: backend
Tier: normal
Milestone: First cut
Parent: other/plans#9
Blocked by: #3, other/plans#4
Summary:
- Save a report.
Do not touch: Permissions
Gate: none
Acceptance:
- [ ] Reports save. (seam: save API)
"""
TRACKING = {
    "projects": [{"repository": "team/project", "board": 5}],
    "milestones": {"stale": False, "data": {"2": {"number": 2, "title": "First cut", "state": "open"},
                                            "3": {"number": 3, "title": "Done cut", "state": "closed"}}},
    "issues": {"data": {}},
}

TIERS = {"normal": ["codex/a/medium"], "hard": ["codex/b/xhigh"], "top": ["claude/c/medium"], "ui": ["claude/d/low"],
         "Fast": ["codex/e/low"]}
TIER = (("Tier: normal", "Tier: normal"),)
KIND = (("Kind: backend\n", ""),)


def tier(value):
    return (("Tier: normal", f"Tier: {value}"),)


def kind(value):
    return (("Kind: backend", f"Kind: {value}"),)


def unread(line):
    return f"{line!r} is not an exact 'Tier: ' or 'Kind: ' line"


TIER_KIND_CASES = (
    (TIER, None, ("normal", "backend")),
    (tier("hard"), None, ("hard", "backend")),
    (tier("Fast"), None, ("Fast", "backend")),
    (tier("ui"), None, ("ui", "backend")),
    (kind("ui"), "'Kind: ui' needs a Claude route and tier 'normal' has none; tiers with one: ui", ("normal", "ui")),
    (tier("ui") + kind("ui"), None, ("ui", "ui")),
    (tier("hard") + kind("ui"), "'Kind: ui' needs a Claude route and tier 'hard' has none; tiers with one: ui",
     ("hard", "ui")),
    (tier("ui") + KIND, "missing 'Kind:' line", ("ui", "ui")),
    (tier("docs") + KIND, "'Tier:' 'docs' is not a configured tier", ("docs", "docs")),
    (tier("UI, simple") + KIND, "'Tier:' 'UI, simple' is not a configured tier", ("UI, simple", "ui")),
    (tier("UI, simple"), "'Tier:' 'UI, simple' is not a configured tier", ("UI, simple", "backend")),
    (tier("fast"), "'Tier:' 'fast' is not a configured tier", ("fast", "backend")),
    (tier("Normal"), "'Tier:' 'Normal' is not a configured tier", ("Normal", "backend")),
    (tier("`normal`"), "'Tier:' '`normal`' is not a configured tier", ("`normal`", "backend")),
    (tier("backend"), "'Tier:' 'backend' is not a configured tier", ("backend", "backend")),
    (tier("easy"), "'Tier:' 'easy' is not a configured tier", ("easy", "backend")),
    (tier("backend, not multi-step"), "'Tier:' 'backend, not multi-step' is not a configured tier",
     ("backend, not multi-step", "backend")),
    (tier("normal\t"), "'Tier:' 'normal\\t' is not a configured tier", ("normal\t", "backend")),
    ((("Tier: normal", "tier: normal"),), unread("tier: normal"), ("tier: normal", "backend")),
    ((("Tier: normal", "TIER: normal"),), unread("TIER: normal"), ("TIER: normal", "backend")),
    ((("Tier: normal", "T\u0131er: normal"),), unread("T\u0131er: normal"), ("T\u0131er: normal", "backend")),
    ((("Tier: normal", "Tier:normal"),), unread("Tier:normal"), ("Tier:normal", "backend")),
    ((("Tier: normal", " Tier: normal"),), unread(" Tier: normal"), (" Tier: normal", "backend")),
    ((("Tier: normal", "\tTier: normal"),), unread("\tTier: normal"), ("\tTier: normal", "backend")),
    ((("Tier: normal", "\u00a0Tier: normal"),), unread("\u00a0Tier: normal"), ("\u00a0Tier: normal", "backend")),
    ((("Tier: normal", "Tier: normal\ntier: easy"),), unread("tier: easy"), ("tier: easy", "backend")),
    ((("Tier: normal", "Tier: normal\nTier: hard"),), "'Tier:' occurs 2 times", ("Tier: hard", "backend")),
    (kind("docs"), "'Kind:' 'docs' is not backend or ui", ("Kind: docs", "docs")),
    (kind("UI"), "'Kind:' 'UI' is not backend or ui", ("Kind: UI", "UI")),
    (kind("`ui`"), "'Kind:' '`ui`' is not backend or ui", ("Kind: `ui`", "`ui`")),
    (kind("backend, ui"), "'Kind:' 'backend, ui' is not backend or ui", ("Kind: backend, ui", "backend, ui")),
    ((("Kind: backend", "kind: ui"),), unread("kind: ui"), ("kind: ui", "backend")),
    ((("Kind: backend", "\u00a0Kind: ui"),), unread("\u00a0Kind: ui"), ("\u00a0Kind: ui", "backend")),
    ((("Kind: backend", "Kind: backend\nKind: ui"),), "'Kind:' occurs 2 times", ("Kind: ui", "backend")),
)


class PublicationGh(FakeGh):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.labels = set()
        self.parent_type = "Feature"
        self.parent_state = "OPEN"
        self.closed = set()
        self.permission = "WRITE"
        self.drift = {}
        self.brief = None

    def __call__(self, args, payload):
        result = super().__call__(args, payload)
        if args[1] != "graphql" and args[2] == "POST" and not result.returncode:
            body = json.loads(payload)
            if args[3].endswith("/issues"):
                self.labels.update(body.get("labels", []))
                self.resumed = {"id": "I41", "number": 41, "url": "https://example.test/41", "parent": None,
                                "projectItems": {"nodes": []}, "blockedBy": {"nodes": []}}
            elif args[3].endswith("/issues/41/labels"):
                self.labels.update(body["labels"])
        return result

    def graphql(self, name, variables):
        data = super().graphql(name, variables)
        if name == "Resolve":
            data["repository"] = {"viewerPermission": self.permission}
            for key, value in data.items():
                if key.startswith("r") and value.get("issue"):
                    issue = value["issue"]
                    state = self.parent_state if issue["id"] == "I9" else "OPEN"
                    issue.update(state="CLOSED" if issue["id"] in self.closed else state,
                                 issueType={"name": self.parent_type})
            if self.resumed:
                title, body = self.brief.split("\n", 1)
                row = {"state": "OPEN", "title": title[2:], "body": body.strip() + "\n",
                       "issueType": {"name": self.role}, "milestone": {"number": 2, "state": "OPEN"},
                       "authorAssociation": "OWNER", "labels": {"nodes": [{"name": n} for n in self.labels]}}
                row.update(self.resumed)
                for card in row["projectItems"]["nodes"]:
                    card.update(isArchived=False, status=self.status and {"name": self.status})
                data["target"]["issue"] = row | self.drift
        elif name == "AddSubIssue":
            self.resumed["parent"] = {"id": variables["parent"]}
        elif name == "AddBlockedBy":
            self.resumed["blockedBy"]["nodes"].append({"id": variables["blocker"]})
        elif name in ("AddCard", "Cards"):
            self.resumed["projectItems"]["nodes"] = [{"id": "CARD", "project": {"id": "BOARD"}}]
        return data


class TicketInvocation:
    def invoke(self, body, gh, *args):
        gh.brief = body
        gh.role = args[args.index("--type") + 1] if "--type" in args else "Task"
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "ticket.md"
        path.write_text(body, encoding="utf-8")
        out, err = io.StringIO(), io.StringIO()
        with (patch("fleet.cli.ticket.tracking", lambda route, **_: TRACKING[route]),
              patch("fleet.cli.ticket.load_machine", lambda: {"tiers": TIERS}),
              patch("fleet.cli.ticket.GitHub", lambda: GitHub(gh)),
              redirect_stdout(out), redirect_stderr(err)):
            code = main(["ticket", "--project", "project", "--body-file", str(path), *args])
        return code, out.getvalue(), err.getvalue()


class TicketCommandTest(TicketInvocation, unittest.TestCase):
    def test_full_ticket_write_sequence(self):
        gh = PublicationGh()
        code, out, err = self.invoke(BODY, gh)

        self.assertEqual((code, err), (0, ""))
        self.assertEqual(json.loads(out), {"number": 41, "url": "https://example.test/41"})
        self.assertEqual(gh.names(), ["Resolve", "GET repos/team/project/labels/tier%3Anormal",
                                      "GET repos/team/project/labels/kind%3Abackend", "POST repos/team/project/issues", "AddSubIssue", "AddBlockedBy",
                                      "AddBlockedBy", "Resolve", "AddCard", "CardField", "SetCardField", "Resolve"])
        created = gh.calls[3][1]
        self.assertEqual(created["labels"], ["tier:normal", "kind:backend"])
        self.assertEqual((created["title"], created["milestone"], created["type"]),
                         ("area / slice: one complete ticket", 2, "Task"))
        self.assertTrue(created["body"].startswith("Outcome: the slice works."))
        self.assertEqual(gh.calls[4][1], {"parent": "I9", "child": "I41"})
        self.assertEqual([call[1]["blocker"] for call in gh.calls[5:7]], ["I3", "I4"])
        resolve = gh.calls[0][1]
        self.assertEqual((resolve["owner"], resolve["board"], resolve["r0o"], resolve["r0n"]),
                         ("team", 5, "other", "plans"))

    def test_missing_milestone_is_refused_with_no_write(self):
        for body, message in ((BODY.replace("Milestone: First cut\n", ""), "missing 'Milestone:'"),
                              (BODY.replace("First cut", "Unknown cut"), "no open milestone"),
                              (BODY.replace("First cut", "Done cut"), "no open milestone")):
            gh = PublicationGh()
            code, out, err = self.invoke(body, gh)
            self.assertEqual((code, out, gh.calls), (1, "", []))
            self.assertIn(message, err)

    def test_duplicated_label_line_is_refused_with_no_write(self):
        gh = PublicationGh()
        code, _, err = self.invoke(BODY + "Tier: hard\n", gh)
        self.assertEqual((code, gh.calls), (1, []))
        self.assertIn("'Tier:' occurs 2 times", err)

    def test_tier_and_kind_lines_are_read_strictly_by_fleet_ticket_and_the_loop(self):
        for edits, refusal, held in TIER_KIND_CASES:
            body = BODY
            for old, new in edits:
                body = body.replace(old, new)
            with self.subTest(edits=edits):
                gh = PublicationGh()
                code, _, err = self.invoke(body, gh)
                if refusal is None:
                    self.assertEqual(code, 0, err)
                else:
                    self.assertEqual((code, gh.calls), (1, []))
                    self.assertIn(refusal, err)
                ticket, info = read_ticket(row(body=body), TIERS)
                self.assertEqual((ticket.tier, info.kind), held)
                if ticket.tier not in TIERS:
                    self.assertIn(f"unknown tier {ticket.tier!r}", unknown_tier(ticket.tier, TIERS))

    def test_other_labels_stay_case_sensitive(self):
        for owned in ("../outside", "src/**"):
            gh = PublicationGh()
            code, out, err = self.invoke(BODY.replace("Owned paths: src/**", f"owned paths: {owned}"), gh)
            self.assertEqual((code, out, gh.calls), (1, "", []), owned)
            self.assertIn("missing 'Owned paths:' line", err)

    def test_prose_owned_paths_are_refused_with_no_write(self):
        for owned in ("the cleanup command and its tests", "`docs/a.md` (only the table)", "../outside"):
            gh = PublicationGh()
            code, out, err = self.invoke(BODY.replace("Owned paths: src/**", f"Owned paths: {owned}"), gh)
            self.assertEqual((code, out, gh.calls), (1, "", []), owned)
            self.assertIn("'Owned paths:' must be comma-separated repository-relative pathspecs", err)

    def test_pathspec_and_none_owned_paths_are_accepted(self):
        for owned in ("none", "`src/a.ts`, tests/**/a*.test.ts, `docs/reference/`"):
            code, _, err = self.invoke(BODY.replace("Owned paths: src/**", f"Owned paths: {owned}"), PublicationGh())
            self.assertEqual(code, 0, err)

    def test_branch_outside_task_ci_is_refused_with_no_write(self):
        gh = PublicationGh()
        body = BODY.replace("`task/area/slice`", "`fix/area/slice`. PR into main.")
        code, out, err = self.invoke(body, gh)
        self.assertEqual((code, out, gh.calls), (1, "", []))
        self.assertIn("branch prefix 'fix/' is outside task CI coverage (task/**, feasibility/**)", err)

    def test_feasibility_branch_with_a_pr_target_is_accepted(self):
        gh = PublicationGh()
        body = BODY.replace("`task/area/slice`", "`feasibility/area/slice`. PR into main.")
        code, _, err = self.invoke(body, gh)
        self.assertEqual((code, err), (0, ""))
        self.assertIn("POST repos/team/project/issues", gh.names())

    def test_card_write_failure_reports_the_created_issue(self):
        code, _, err = self.invoke(BODY, PublicationGh(fail={"SetCardField"}))
        report = json.loads(err)
        self.assertEqual((code, report["number"], report["done"]),
                         (1, 41, ["issue", "label", "parent", "blocked by team/project#3", "blocked by other/plans#4",
                                  "card"]))

    def test_card_the_board_added_first_is_reused(self):
        gh = PublicationGh(fail={"AddCard"})
        code, _, err = self.invoke(BODY, gh)

        self.assertEqual((code, err), (0, ""))
        self.assertEqual(gh.names()[8:11], ["AddCard", "Cards", "CardField"])

    def test_unknown_blocker_is_refused_before_the_issue_is_created(self):
        gh = PublicationGh(missing={4})
        code, _, err = self.invoke(BODY, gh)
        self.assertEqual((code, gh.names()), (1, ["Resolve"]))
        self.assertIn("issue other/plans#4 not found", err)

    def test_failure_partway_reports_the_issue_and_a_rerun_resumes(self):
        gh = PublicationGh(fail={"AddBlockedBy"})
        code, out, err = self.invoke(BODY, gh)
        report = json.loads(err)
        self.assertEqual((code, out), (1, ""))
        self.assertEqual((report["number"], report["done"]), (41, ["issue", "label", "parent"]))
        self.assertIn("--issue 41", report["resume"])
        self.assertTrue({"AddCard", "SetCardField"}.isdisjoint(gh.names()))

        resumed = {"id": "I41", "number": 41, "url": "https://example.test/41", "parent": {"id": "I9"},
                   "projectItems": {"nodes": []}, "blockedBy": {"nodes": [{"id": "I3"}]}}
        gh = PublicationGh(resumed=resumed)
        code, out, err = self.invoke(BODY, gh, "--issue", "41")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(json.loads(out)["number"], 41)
        self.assertEqual(gh.names(), ["Resolve", "GET repos/team/project/issues/41",
                                      "GET repos/team/project/labels/kind%3Abackend", "GET repos/team/project/labels/tier%3Anormal",
                                      "POST repos/team/project/issues/41/labels", "AddBlockedBy", "Resolve", "AddCard", "CardField",
                                      "SetCardField", "Resolve"])
        self.assertEqual(gh.calls[5][1], {"issue": "I41", "blocker": "I4"})

    def test_a_resumed_link_failure_keeps_the_card_out_of_todo(self):
        resumed = {"id": "I41", "number": 41, "url": "https://example.test/41", "parent": {"id": "I9"},
                   "projectItems": {"nodes": []}, "blockedBy": {"nodes": [{"id": "I3"}]}}
        gh = PublicationGh(fail={"AddBlockedBy"}, resumed=resumed)
        code, _, err = self.invoke(BODY, gh, "--issue", "41")
        report = json.loads(err)
        self.assertEqual((code, report["done"]), (1, ["label"]))
        self.assertIn("--issue 41", report["resume"])
        self.assertTrue({"AddCard", "SetCardField"}.isdisjoint(gh.names()))
        self.assertIsNone(gh.status)

    def test_a_resumed_ticket_adds_tier_and_kind_without_overwriting_an_operator_hold_change(self):
        resumed = {"id": "I41", "number": 41, "url": "https://example.test/41", "parent": {"id": "I9"},
                   "projectItems": {"nodes": [{"id": "CARD", "project": {"id": "BOARD"}}]},
                   "blockedBy": {"nodes": [{"id": "I3"}, {"id": "I4"}]}}
        for before, after in ((set(), {"held"}), ({"held"}, set())):
            with self.subTest(before=before, after=after):
                gh = RacingLabels(before, after, resumed=resumed)
                gh.status = "Todo"
                code, _, err = self.invoke(BODY, gh, "--issue", "41")
                self.assertEqual((code, err), (0, ""))
                self.assertNotIn("PATCH repos/team/project/issues/41", gh.names())
                self.assertEqual(gh.labels, after | {"tier:normal", "kind:backend"})


class TicketAuditTest(unittest.TestCase):
    def invoke(self, *args, sample):
        out, err, reads = io.StringIO(), io.StringIO(), []

        def tracking(route, **query):
            reads.append((route, query))
            return sample if route == "issues" else TRACKING[route]

        with (patch("fleet.cli.ticket.tracking", tracking),
              patch("fleet.cli.ticket.load_project", lambda _: {"repository": "team/project"}),
              patch("fleet.cli.ticket.GitHub", side_effect=AssertionError("the audit writes nothing")),
              redirect_stdout(out), redirect_stderr(err)):
            code = main(["ticket", "--audit", *args])
        return code, out.getvalue(), err.getvalue(), reads

    def sample(self, **changes):
        contract = {"record": "task", "status": "review", "protected": [], "findings": [
            {"field": "Gate", "code": "missing", "message": "missing", "scope": "active", "conclusive": True}]}
        return {"data": [{"number": 7, "title": "One", "state": "open", "card": None, "contract": contract}],
                "stale": False, "age_seconds": 1, "error": None} | changes

    def test_audit_reports_by_issue_and_field_from_one_list_read(self):
        for args in ((), ("--project", "project")):
            code, out, err, reads = self.invoke(*args, sample=self.sample())
            self.assertEqual((code, err), (0, ""))
            report = json.loads(out)
            self.assertEqual((report["repository"], report["needs_review"]), ("team/project", ["team/project#7"]))
            self.assertEqual(report["active"][0]["findings"][0]["field"], "Gate")
            self.assertEqual(reads, [("projects", {}), ("issues", {"repo": "team/project"})])

    def test_audit_marks_a_stale_list_and_refuses_an_unusable_one(self):
        code, out, _, _ = self.invoke(sample=self.sample(stale=True))
        self.assertEqual((code, json.loads(out)["stale"]), (0, True))
        for sample, message in ((self.sample(data=None), "issues are not available"),
                                (self.sample(data=[{"number": 7}]), "restart fleet serve")):
            code, out, err, _ = self.invoke(sample=sample)
            self.assertEqual((code, out), (1, ""))
            self.assertIn(message, err)

    def test_audit_refuses_options_that_belong_to_writes(self):
        for args in (("--issue", "7"), ("--blocker", "3"), ("--reason", "done")):
            code, out, err, reads = self.invoke(*args, sample=self.sample())
            self.assertEqual((code, out, reads), (1, "", []))
            self.assertIn("--audit takes only --project", err)


class RacingLabels(PublicationGh):
    def __init__(self, before, after, **kwargs):
        super().__init__(**kwargs)
        self.labels, self.after = set(before), set(after)

    def __call__(self, args, payload):
        if args[1] == "graphql" or not args[3].startswith("repos/team/project/issues/41"):
            return super().__call__(args, payload)
        method, path, body = args[2], args[3], json.loads(payload)
        self.calls.append((f"{method} {path}", body))
        if method == "GET":
            reply = self.reply(0, {"labels": [{"name": name} for name in sorted(self.labels)]})
            self.labels = (self.labels - {"held"}) | self.after
            return reply
        if method == "PATCH":
            self.labels = set(body["labels"])
            return self.reply(0, {"labels": [{"name": name} for name in sorted(self.labels)]})
        self.labels |= set(body["labels"])
        return self.reply(0, [{"name": name} for name in sorted(self.labels)])
