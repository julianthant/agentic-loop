import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from fleet.cli import main
from fleet.github.client import GitHub
from tests.github.fake import FakeGh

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
"""
TRACKING = {
    "projects": [{"repository": "team/project", "board": 5}],
    "milestones": {"stale": False, "data": {"2": {"number": 2, "title": "First cut", "state": "open"},
                                            "3": {"number": 3, "title": "Done cut", "state": "closed"}}},
}

TIERS = {"normal": ["codex/a/medium"], "hard": ["codex/b/xhigh"], "top": ["claude/c/medium"], "ui": ["claude/d/low"]}


class TicketCommandTest(unittest.TestCase):
    def invoke(self, body, gh, *args, tiers=TIERS):
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "ticket.md"
        path.write_text(body, encoding="utf-8")
        out, err = io.StringIO(), io.StringIO()
        with (patch("fleet.cli.ticket.tracking", lambda route, **_: TRACKING[route]),
              patch("fleet.cli.ticket.load_machine", lambda: {"tiers": tiers}),
              patch("fleet.cli.ticket.GitHub", lambda: GitHub(gh)),
              redirect_stdout(out), redirect_stderr(err)):
            code = main(["ticket", "--project", "project", "--body-file", str(path), *args])
        return code, out.getvalue(), err.getvalue()

    def test_full_ticket_write_sequence(self):
        gh = FakeGh()
        code, out, err = self.invoke(BODY, gh)

        self.assertEqual((code, err), (0, ""))
        self.assertEqual(json.loads(out), {"number": 41, "url": "https://example.test/41"})
        self.assertEqual(gh.names(), ["Resolve", "POST repos/team/project/issues", "AddSubIssue", "AddCard",
                                      "CardField", "SetCardField", "AddBlockedBy", "AddBlockedBy"])
        created = gh.calls[1][1]
        self.assertEqual((created["title"], created["milestone"], created["type"]),
                         ("area / slice: one complete ticket", 2, "Task"))
        self.assertTrue(created["body"].startswith("Outcome: the slice works."))
        self.assertEqual(gh.calls[2][1], {"parent": "I9", "child": "I41"})
        self.assertEqual([call[1]["blocker"] for call in gh.calls[-2:]], ["I3", "I4"])
        resolve = gh.calls[0][1]
        self.assertEqual((resolve["owner"], resolve["board"], resolve["r0o"], resolve["r0n"]),
                         ("team", 5, "other", "plans"))

    def test_missing_milestone_is_refused_with_no_write(self):
        for body, message in ((BODY.replace("Milestone: First cut\n", ""), "missing 'Milestone:'"),
                              (BODY.replace("First cut", "Unknown cut"), "no open milestone"),
                              (BODY.replace("First cut", "Done cut"), "no open milestone")):
            gh = FakeGh()
            code, out, err = self.invoke(body, gh)
            self.assertEqual((code, out, gh.calls), (1, "", []))
            self.assertIn(message, err)

    def test_duplicated_label_line_is_refused_with_no_write(self):
        gh = FakeGh()
        code, _, err = self.invoke(BODY + "Tier: hard\n", gh)
        self.assertEqual((code, gh.calls), (1, []))
        self.assertIn("'Tier:' occurs 2 times", err)

    def test_a_tier_outside_the_configured_tiers_is_refused_with_no_write(self):
        for tier in ("backend", "easy", "backend, not multi-step", "operator live run"):
            gh = FakeGh()
            code, out, err = self.invoke(BODY.replace("Tier: normal", f"Tier: {tier}"), gh)
            self.assertEqual((code, out, gh.calls), (1, "", []), tier)
            self.assertIn(f"'Tier:' {tier!r} is not a configured tier (hard, normal, top, ui)", err)

    def test_a_kind_other_than_backend_or_ui_is_refused_with_no_write(self):
        for kind in ("docs", "backend, ui"):
            gh = FakeGh()
            code, out, err = self.invoke(BODY.replace("Kind: backend", f"Kind: {kind}"), gh)
            self.assertEqual((code, out, gh.calls), (1, "", []), kind)
            self.assertIn(f"'Kind:' {kind!r} is not backend or ui", err)

    def test_a_tier_or_kind_line_in_another_case_or_indented_counts_as_a_duplicate(self):
        for extra, label in (("tier: easy\n", "Tier"), ("  Tier: easy\n", "Tier"), ("\u00a0Tier: easy\n", "Tier"),
                             ("kind: docs\n", "Kind"), ("\tKIND: docs\n", "Kind"), ("\u00a0\u2003Kind: docs\n", "Kind")):
            gh = FakeGh()
            code, out, err = self.invoke(BODY.replace("Outcome:", f"{extra}Outcome:"), gh)
            self.assertEqual((code, out, gh.calls), (1, "", []), extra)
            self.assertIn(f"'{label}:' occurs 2 times", err)

    def test_an_unrecognized_tier_label_is_refused_as_missing(self):
        gh = FakeGh()
        code, out, err = self.invoke(BODY.replace("Tier: normal", "T\u0131er: normal"), gh)
        self.assertEqual((code, out, gh.calls), (1, "", []))
        self.assertIn("missing 'Tier:' line", err)

    def test_other_labels_stay_case_sensitive(self):
        for owned in ("../outside", "src/**"):
            gh = FakeGh()
            code, out, err = self.invoke(BODY.replace("Owned paths: src/**", f"owned paths: {owned}"), gh)
            self.assertEqual((code, out, gh.calls), (1, "", []), owned)
            self.assertIn("missing 'Owned paths:' line", err)

    def test_a_mixed_case_tier_key_is_matched_exactly_before_the_casefold_fallback(self):
        for tiers, accepted, refused in (({"Fast": ["codex/a/low"]}, ("Fast",), ("fast", "FAST")),
                                         ({"Fast": ["codex/a/low"], "fast": ["codex/b/low"]}, ("Fast", "fast", "FAST"), ()),
                                         ({"normal": ["codex/a/low"]}, ("normal", "Normal", "NORMAL"), ("Fast",))):
            for tier in accepted:
                code, _, err = self.invoke(BODY.replace("Tier: normal", f"Tier: {tier}"), FakeGh(), tiers=tiers)
                self.assertEqual(code, 0, (tiers, tier, err))
            for tier in refused:
                gh = FakeGh()
                code, _, err = self.invoke(BODY.replace("Tier: normal", f"Tier: {tier}"), gh, tiers=tiers)
                self.assertEqual((code, gh.calls), (1, []), (tiers, tier))
                self.assertIn(f"'Tier:' {tier!r} is not a configured tier", err)

    def test_every_configured_tier_and_both_kinds_are_accepted(self):
        for tier in TIERS:
            for kind in ("backend", "ui", "`UI`"):
                body = BODY.replace("Tier: normal", f"Tier: {tier}").replace("Kind: backend", f"Kind: {kind}")
                code, _, err = self.invoke(body, FakeGh())
                self.assertEqual(code, 0, (tier, kind, err))

    def test_prose_owned_paths_are_refused_with_no_write(self):
        for owned in ("the cleanup command and its tests", "`docs/a.md` (only the table)", "../outside"):
            gh = FakeGh()
            code, out, err = self.invoke(BODY.replace("Owned paths: src/**", f"Owned paths: {owned}"), gh)
            self.assertEqual((code, out, gh.calls), (1, "", []), owned)
            self.assertIn("'Owned paths:' must be comma-separated repository-relative pathspecs", err)

    def test_pathspec_and_none_owned_paths_are_accepted(self):
        for owned in ("none", "`src/a.ts`, tests/**/a*.test.ts, `docs/reference/`"):
            code, _, err = self.invoke(BODY.replace("Owned paths: src/**", f"Owned paths: {owned}"), FakeGh())
            self.assertEqual(code, 0, err)

    def test_branch_outside_task_ci_is_refused_with_no_write(self):
        gh = FakeGh()
        body = BODY.replace("`task/area/slice`", "`fix/area/slice`. PR into main.")
        code, out, err = self.invoke(body, gh)
        self.assertEqual((code, out, gh.calls), (1, "", []))
        self.assertIn("branch prefix 'fix/' is outside task CI coverage (task/**, feasibility/**)", err)

    def test_feasibility_branch_with_a_pr_target_is_accepted(self):
        gh = FakeGh()
        body = BODY.replace("`task/area/slice`", "`feasibility/area/slice`. PR into main.")
        code, _, err = self.invoke(body, gh)
        self.assertEqual((code, err), (0, ""))
        self.assertIn("POST repos/team/project/issues", gh.names())

    def test_card_write_failure_reports_the_created_issue(self):
        code, _, err = self.invoke(BODY, FakeGh(fail={"SetCardField"}))
        report = json.loads(err)
        self.assertEqual((code, report["number"], report["done"]), (1, 41, ["issue", "parent", "card"]))

    def test_card_the_board_added_first_is_reused(self):
        gh = FakeGh(fail={"AddCard"})
        code, _, err = self.invoke(BODY, gh)

        self.assertEqual((code, err), (0, ""))
        self.assertEqual(gh.names()[3:6], ["AddCard", "Cards", "CardField"])

    def test_unknown_blocker_is_refused_before_the_issue_is_created(self):
        gh = FakeGh(missing={4})
        code, _, err = self.invoke(BODY, gh)
        self.assertEqual((code, gh.names()), (1, ["Resolve"]))
        self.assertIn("issue other/plans#4 not found", err)

    def test_failure_partway_reports_the_issue_and_a_rerun_resumes(self):
        gh = FakeGh(fail={"AddBlockedBy"})
        code, out, err = self.invoke(BODY, gh)
        report = json.loads(err)
        self.assertEqual((code, out), (1, ""))
        self.assertEqual((report["number"], report["done"]), (41, ["issue", "parent", "card", "status"]))
        self.assertIn("--issue 41", report["resume"])

        resumed = {"id": "I41", "number": 41, "url": "https://example.test/41", "parent": {"id": "I9"},
                   "projectItems": {"nodes": [{"id": "CARD", "project": {"id": "BOARD"}}]},
                   "blockedBy": {"nodes": [{"id": "I3"}]}}
        gh = FakeGh(resumed=resumed)
        gh.status = "Todo"
        code, out, err = self.invoke(BODY, gh, "--issue", "41")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(json.loads(out)["number"], 41)
        self.assertEqual(gh.names(), ["Resolve", "CardField", "AddBlockedBy"])
        self.assertEqual(gh.calls[-1][1], {"issue": "I41", "blocker": "I4"})
