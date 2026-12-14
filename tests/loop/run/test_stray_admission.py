from unittest.mock import patch

from fleet.github.client import GitHub
from fleet.loop.decide import HOLD_LABEL
from fleet.store.runs import save_bug
from tests.github.fake import FakeGh
from tests.loop.run.support import LoopCase, row

BODY = """Outcome: Restore the failing check.
Stop when: Task CI passes.
Owned paths: tests/
Branch: `task/check`
Checks: Task CI
Skills: tdd
Kind: backend
Tier: normal
Milestone: M1
Blocked by: #3
"""


class StrayAdmissionTest(LoopCase):
    def setUp(self):
        super().setUp()
        self.enterContext(patch("fleet.github.blockers.project_database", return_value=self.project.database))

    def test_an_auto_filed_issue_stays_with_filing_until_its_record_is_complete(self):
        origin = "a" * 32
        filed = row(body=f"{BODY}<!-- fleet-runner:{origin}:create:{"b" * 12} -->\n")
        filed.update(card=None, milestone=None, labels=[{"name": HOLD_LABEL}])
        self.tracking.rows = [filed]
        self.tracking.milestones = lambda repo: {"1": {"number": 1, "title": "M1", "state": "open"}}
        self.tracking.project_board = lambda repo: 5
        gh = FakeGh(resumed={"id": "I1", "number": 1, "url": "https://example.test/1", "state": "OPEN",
                             "milestone": None, "parent": None, "projectItems": {"nodes": []},
                             "blockedBy": {"nodes": []}})
        with patch.object(GitHub, "__init__", lambda client: setattr(client, "_run", gh)):
            self.check()
            save_bug(self.project.database, 1, [("key", "tests/a")], stage="labelled", origin=origin, identity="b" * 12)
            self.check()
            self.assertEqual(gh.calls, [])
            save_bug(self.project.database, 1, [("key", "tests/a")], stage="complete", origin=origin, identity="b" * 12)
            self.check()
        self.assertEqual(1, gh.names().count("AddCard"))

    def test_lost_add_card_receipt_sets_todo_on_retry(self):
        self.check_admission_retry("AddCard")

    def test_failed_status_write_sets_todo_on_retry(self):
        self.check_admission_retry("SetCardField")

    def test_retry_preserves_an_existing_status(self):
        self.check_admission_retry("AddCard", existing_status="In Progress")

    def check_admission_retry(self, failure, existing_status=None):
        held = row(body=BODY)
        held.update(card=None, milestone=None, labels=[{"name": HOLD_LABEL}])
        self.tracking.rows = [held]
        self.tracking.milestones = lambda repo: {"1": {"number": 1, "title": "M1", "state": "open"}}
        self.tracking.project_board = lambda repo: 5
        items = []
        target = {"id": "I1", "number": 1, "url": "https://example.test/1", "state": "OPEN",
                  "milestone": None, "parent": None, "projectItems": {"nodes": items}, "blockedBy": {"nodes": []}}
        gh = FakeGh(fail={failure}, resumed=target)

        def call(args, payload):
            response = gh(args, payload)
            if gh.names()[-1] == "AddCard":
                items.append({"id": "CARD", "project": {"id": "BOARD"}})
            return response

        with patch.object(GitHub, "__init__", lambda client: setattr(client, "_run", call)):
            self.check()
            self.assertTrue(any("ticket admission failed" in line and failure in line for line in self.logs))
            self.assertIsNone(gh.status)
            held["card"] = {"id": "CARD", "status": None}
            gh.status = existing_status
            gh.fail.clear()
            self.check()
            self.check()

        self.assertEqual(existing_status or "Todo", gh.status)
        self.assertEqual(1, len(items))
        self.assertEqual(1, gh.names().count("AddCard"))
        self.assertEqual(1, gh.names().count("AddBlockedBy"))
        self.assertEqual(int(failure == "SetCardField") + int(existing_status is None),
                         gh.names().count("SetCardField"))

    def test_complete_held_issue_is_added_once_and_incomplete_issue_is_logged_daily(self):
        held = row(body=BODY)
        held.update(card=None, milestone=None, labels=[{"name": HOLD_LABEL}])
        incomplete = row(number=2, body=BODY.replace("Checks: Task CI\n", ""))
        incomplete["card"] = None
        closed_milestone = row(number=4, body=BODY.replace("Milestone: M1", "Milestone: M2"))
        closed_milestone["card"] = None
        self.tracking.rows = [held, incomplete, row(number=3, status="Backlog"), closed_milestone]
        self.tracking.milestones = lambda repo: {"1": {"number": 1, "title": "M1", "state": "open"},
                                                 "2": {"number": 2, "title": "M2", "state": "closed"}}
        self.tracking.project_board = lambda repo: 5
        target = {"id": "I1", "number": 1, "url": "https://example.test/1", "state": "OPEN",
                  "milestone": None, "parent": None, "projectItems": {"nodes": []}, "blockedBy": {"nodes": []}}
        gh = FakeGh(resumed=target)

        def call(args, payload):
            response = gh(args, payload)
            if gh.names()[-1] == "AddCard":
                target["projectItems"]["nodes"].append({"id": "CARD", "project": {"id": "BOARD"}})
            return response

        with patch.object(GitHub, "__init__", lambda client: setattr(client, "_run", call)):
            self.check()
            self.check()
            self.assertFalse(any("ticket admission failed" in line for line in self.logs), self.logs)
            self.assertEqual(1, gh.names().count("AddCard"))
            self.assertEqual(1, gh.names().count("SetCardField"))
            self.assertEqual(1, gh.names().count("AddBlockedBy"))
            self.assertIn(("AddBlockedBy", {"issue": "I1", "blocker": "I3"}), gh.calls)
            self.assertIn(("PATCH repos/example-org/example-app/issues/1", {"milestone": 1}), gh.calls)
            self.assertEqual("Todo", gh.status)
            self.assertEqual({1}, {fields["targeti"] for name, fields in gh.calls if name == "Resolve"})
            self.assertTrue(any("#4" in line and "no open milestone" in line for line in self.logs))
            self.assertEqual(1, sum("#2" in line and "missing 'Checks:'" in line for line in self.logs))

            held["card"] = {"status": {"name": "Todo"}}
            held["milestone"] = {"title": "M1"}
            self.clock.now += 86400
            self.check()
            self.assertEqual([], self.leases())
            self.assertEqual(2, sum("#2" in line and "missing 'Checks:'" in line for line in self.logs))
