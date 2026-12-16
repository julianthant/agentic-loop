import json
import unittest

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
        for drift in ({}, {"title": "Other"}, {"body": "Edited"}, {"state": "CLOSED"},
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
                if name == "CardField" and self.names().count(name) == 2:
                    self.status = "In Progress"
                return super().graphql(name, variables)

        gh = Started()
        code, _, err = self.invoke(self.body, gh)
        self.assertEqual((code, gh.status), (1, "In Progress"), err)
        self.assertNotIn("SetCardField", gh.names())
