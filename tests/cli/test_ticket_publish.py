import json
import unittest

from tests.github.fake import FakeGh

FEATURE = """# Reports
Summary:
- Save reports.
Outcome: Reports can be downloaded.
Milestone: First cut
Acceptance:
- The download works.
"""
BUG = "Observed: Empty file\nExpected: One row\nReproduction: Download report 7\n"


class PublicationGh(FakeGh):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.labels = set()
        self.parent_type = "Feature"
        self.parent_state = "OPEN"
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
                    value["issue"].update(state=self.parent_state if value["issue"]["id"] == "I9" else "OPEN",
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


class ManualPublicationTest(unittest.TestCase):
    def setUp(self):
        from tests.cli.test_ticket import BODY, TicketCommandTest
        self.body = BODY
        self.invoke = TicketCommandTest.invoke.__get__(self)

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
