import json
import unittest
from pathlib import Path

from tests.cli.test_ticket import BODY, PublicationGh, TicketInvocation

FEATURE = """# Reports
Summary:
- Save reports.
Outcome: Reports can be downloaded.
Milestone: First cut
Acceptance:
- The download works.
"""
BUG = "Observed: Empty file\nExpected: One row\nReproduction: Download report 7\n"


class ManualPublicationTest(TicketInvocation, unittest.TestCase):
    body = BODY

    def test_documented_manual_briefs_publish(self):
        docs = Path(__file__).parents[2] / "docs"
        for file, headings, level in (("tickets.md", ("Task", "Standalone", "Feature"), "###"),
                                      ("ticket-authoring.md", ("Feature", "Task", "Bug"), "##")):
            text = (docs / file).read_text(encoding="utf-8")
            for heading in headings:
                with self.subTest(file=file, heading=heading):
                    section = text.split(f"{level} {heading}\n", 1)[1]
                    brief = section.split("```text\n", 1)[1].split("```", 1)[0]
                    role = "Task" if heading == "Standalone" else heading
                    code, _, err = self.invoke(brief, PublicationGh(), "--type", role)
                    self.assertEqual(code, 0, err)

    def test_closed_blocker_stops_publication_before_writes(self):
        for blocker in ("I3", "I4"):
            gh = PublicationGh()
            gh.closed.add(blocker)
            code, _, err = self.invoke(self.body, gh)
            self.assertEqual((code, gh.names()), (1, ["Resolve"]), err)
            self.assertIn("Blocked by must name open issues", err)

    def test_feature_and_bug(self):
        for role, brief in (("Feature", FEATURE), ("Bug", self.body + BUG)):
            gh = PublicationGh()
            code, _, err = self.invoke(brief, gh, "--type", role)
            self.assertEqual(code, 0, err)
            created = dict(gh.calls)["POST repos/team/project/issues"]
            self.assertEqual(created["type"], role)
            self.assertIn("AddCard", gh.names())
            if role == "Feature":
                self.assertNotIn("labels", created)
                self.assertNotIn("SetCardField", gh.names())

    def test_invalid_briefs_never_reach_github(self):
        for field in ("Gate", "Summary", "Acceptance", "Parent", "Blocked by", "Do not touch"):
            brief = self.body.replace(field + ":", "Removed:")
            self.assert_refused(brief)
        for field in ("Observed", "Expected", "Reproduction"):
            self.assert_refused(self.body + BUG.replace(field + ":", "Removed:"), "--type", "Bug")
        for extra in ("Branch: task/new", " gate: none", "Acceptance:", "Standalone: approved - repair"):
            self.assert_refused(self.body + extra)
        for old, new in (("other/plans#9", "none"), ("task/area/slice", "task/a..b"),
                         ("Tier: normal", "Tier: top"), ("#3", "#0"), ("#3", "other/plans#4")):
            self.assert_refused(self.body.replace(old, new))
        self.assert_refused(FEATURE + "Tier: normal", "--type", "Feature")
        self.assert_refused(FEATURE.split("Acceptance:")[0], "--type", "Feature")
        self.assert_refused(self.body, "--issue", "0")

    def assert_refused(self, brief, *args):
        gh = PublicationGh()
        code, _, err = self.invoke(brief, gh, *args)
        self.assertEqual((code, gh.calls), (1, []), err)

    def test_parent_and_standalone_authority(self):
        for field, value in (("parent_type", "Task"), ("parent_state", "CLOSED"), ("permission", "READ")):
            gh = PublicationGh()
            setattr(gh, field, value)
            standalone = self.body.replace("other/plans#9", "none\nStandalone: approved - one repair")
            code, _, err = self.invoke(standalone if field == "permission" else self.body, gh)
            self.assertEqual((code, gh.names()), (1, ["Resolve"]), err)
        self.assertEqual(self.invoke(standalone, PublicationGh())[0], 0)

    def test_readback_detects_dropped_writes_before_admission(self):
        for drift in ({"parent": None}, {"blockedBy": {"nodes": []}}, {"milestone": None},
                      {"labels": {"nodes": []}}):
            gh = PublicationGh()
            gh.drift = drift
            code, _, err = self.invoke(self.body, gh)
            self.assertEqual((code, json.loads(err)["number"]), (1, 41))
            self.assertNotIn("AddCard", gh.names())

    def test_retry_checks_identity_links_and_status_and_replays_without_writes(self):
        card = {"id": "CARD", "project": {"id": "BOARD"}, "isArchived": False, "status": {"name": "Todo"}}
        partial = [{key: {"nodes": [], "pageInfo": {"hasNextPage": True}}}
                   for key in ("labels", "blockedBy", "projectItems")]
        for drift in ({}, *partial, {"projectItems": {"nodes": [card | {"isArchived": True}]}},
                      {"projectItems": {"nodes": [card, card | {"id": "SECOND"}]}}, {"title": "Other"}, {"body": "Edited"}, {"state": "CLOSED"},
                      {"issueType": {"name": "Bug"}}, {"parent": {"id": "other"}},
                      {"blockedBy": {"nodes": [{"id": "extra"}]}}, {"milestone": {"number": 8}},
                      {"labels": {"nodes": [{"name": "tier:hard"}]}}, {"status": "In Progress"}):
            gh = PublicationGh()
            self.assertEqual(self.invoke(self.body, gh)[0], 0)
            gh.calls.clear()
            gh.drift = drift.copy()
            gh.status = gh.drift.pop("status", "Todo")
            code, _, err = self.invoke(self.body, gh, "--issue", "41")
            self.assertEqual(code, int(bool(drift)), (drift, err))
            self.assertTrue(set(gh.names()) <= {"Resolve", "GET repos/team/project/issues/41", "CardField"})

    def test_status_change_on_last_card_read_is_preserved(self):
        class Started(PublicationGh):
            def graphql(self, name, variables):
                if name == "CardField":
                    self.status = "In Progress"
                return super().graphql(name, variables)

        gh = Started()
        code, _, err = self.invoke(self.body, gh)
        self.assertEqual((code, gh.status), (1, "In Progress"), err)
        self.assertNotIn("SetCardField", gh.names())
