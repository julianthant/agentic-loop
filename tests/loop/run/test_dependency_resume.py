from unittest.mock import patch

from fleet.store import DecisionsStore

from .support import REPO, row
from .test_rounds import RoundCase


OTHER = "other-org/library"


def link(number, repository=REPO):
    return {"number": number, "state": "OPEN", "repository": {"nameWithOwner": repository}}


class DependencyResumeTest(RoundCase):
    def flags(self, result):
        return [flag["reason"] for flag in result["decisions"] if flag["issue"] == 1]

    def published(self):
        return [row.subject for row in DecisionsStore(self.accounts.path).list_decisions()
                if row.kind == "stuck" and row.subject.startswith("#1 ")]

    def name_branch(self, branch):
        self.tracking.rows[0]["body"] = f"Tier: normal\nKind: backend\nBranch: `{branch}`"

    def refuse_branch(self):
        self.assertEqual(self.invoke("--blocked", "Waiting on: issue:2")[0], 0)
        self.tracking.rows.append(row(2, status="In Progress") | {"state": "closed"})
        self.name_branch("task/b")
        for _ in range(3):
            result = self.check()
        for [reason] in (self.flags(result), self.published()):
            self.assertIn("task/b", reason)

    def serve_other_repository(self, state):
        fresh_issue = self.tracking.fresh_issue

        def lookup(repo, number):
            return row(number) | {"state": state} if repo == OTHER else fresh_issue(repo, number)

        self.enterContext(patch.object(self.tracking, "fresh_issue", side_effect=lookup))

    def test_a_null_head_round_resumes_when_its_closed_dependency_is_still_listed_open_on_the_ticket(self):
        self.assertEqual(self.invoke("--blocked", "Waiting on: issue:2")[0], 0)
        self.assertIsNone(self.ticket().head_sha)
        self.tracking.rows.append(row(2, status="In Progress") | {"state": "closed"})
        self.tracking.rows[0]["blocked_by"].append({"number": 2, "state": "OPEN", "repository": {"nameWithOwner": REPO}})
        for _ in range(3):
            result = self.check()
        self.assertEqual((len(self.starts()), len(self.leases())), (1, 1))
        self.assertIsNone(self.ticket().blocked)
        self.assertEqual(result["decisions"], [])

    def test_a_closed_dependency_behind_another_open_blocker_names_that_blocker(self):
        self.assertEqual(self.invoke("--blocked", "Waiting on: issue:2")[0], 0)
        self.tracking.rows.extend([row(2, status="In Progress") | {"state": "closed"}, row(3, status="In Progress")])
        self.tracking.rows[0]["blocked_by"].append({"number": 3, "state": "OPEN", "repository": {"nameWithOwner": REPO}})
        result = self.check()
        self.assertEqual((self.starts(), self.leases()), ([], []))
        [flag] = [flag for flag in result["decisions"] if flag["issue"] == 1]
        self.assertEqual(flag["condition"], "dependency-resume")
        self.assertIn("#3", flag["reason"])

    def test_a_resume_the_start_refuses_is_listed_with_its_reason(self):
        self.assertEqual(self.invoke("--blocked", "Waiting on: issue:2")[0], 0)
        self.tracking.rows.append(row(2, status="In Progress") | {"state": "closed"})
        self.tracking.rows[0]["body"] = self.tracking.rows[0]["body"].replace("task/a", "task/b")
        for _ in range(3):
            result = self.check()
        self.assertEqual((self.starts(), self.leases()), ([], []))
        [flag] = [flag for flag in result["decisions"] if flag["issue"] == 1]
        self.assertEqual(flag["condition"], "dependency-resume")
        self.assertIn("task/b", flag["reason"])

    def test_another_repositorys_open_blocker_with_the_closed_dependencys_number_still_blocks_the_plan(self):
        self.assertEqual(self.invoke("--blocked", "Waiting on: issue:2")[0], 0)
        self.tracking.rows.append(row(2, status="In Progress") | {"state": "closed"})
        self.tracking.rows[0]["blocked_by"] = [link(2), link(2, OTHER)]
        for _ in range(3):
            result = self.check()
        self.assertEqual((self.starts(), self.leases()), ([], []))
        [reason] = self.flags(result)
        self.assertIn(f"{OTHER}#2", reason)
        self.assertNotIn(" #2", reason)

    def test_a_fresh_read_that_adds_another_repositorys_blocker_with_the_same_number_refuses_the_start(self):
        self.assertEqual(self.invoke("--blocked", "Waiting on: issue:2")[0], 0)
        self.tracking.rows.append(row(2, status="In Progress") | {"state": "closed"})
        fresh_issue = self.tracking.fresh_issue

        def lookup(repo, number):
            found = fresh_issue(repo, number)
            return found | {"blocked_by": [link(2), link(2, OTHER)]} if number == 1 else found

        with patch.object(self.tracking, "fresh_issue", side_effect=lookup):
            for _ in range(3):
                result = self.check()
        self.assertEqual((self.starts(), self.leases()), ([], []))
        [reason] = self.flags(result)
        self.assertIn(f"{OTHER}#2", reason)

    def test_a_closed_dependency_in_another_repository_resumes_past_its_stale_open_link(self):
        self.assertEqual(self.invoke("--blocked", f"Waiting on: {OTHER}#2")[0], 0)
        self.serve_other_repository("closed")
        self.tracking.rows[0]["blocked_by"] = [link(2, "Other-Org/Library")]
        for _ in range(4):
            result = self.check()
        self.assertEqual((len(self.starts()), len(self.leases())), (1, 1))
        self.assertEqual(self.flags(result), [])

    def test_a_local_open_blocker_with_the_closed_external_dependencys_number_still_blocks(self):
        self.assertEqual(self.invoke("--blocked", f"Waiting on: {OTHER}#2")[0], 0)
        self.serve_other_repository("closed")
        self.tracking.rows.append(row(2, status="In Progress"))
        self.tracking.rows[0]["blocked_by"] = [link(2, OTHER), link(2)]
        for _ in range(4):
            result = self.check()
        self.assertEqual((self.starts(), self.leases()), ([], []))
        [reason] = self.flags(result)
        self.assertIn("blocked by #2", reason)

    def test_a_new_blocker_replaces_the_refusal_whose_cause_was_corrected(self):
        self.refuse_branch()
        self.name_branch("task/a")
        self.tracking.rows.append(row(3, status="In Progress"))
        self.tracking.rows[0]["blocked_by"] = [link(3)]
        for _ in range(2):
            result = self.check()
            for [reason] in (self.flags(result), self.published()):
                self.assertIn("#3", reason)
                self.assertNotIn("task/b", reason)

    def test_a_start_refused_for_a_new_reason_replaces_the_published_reason(self):
        self.refuse_branch()
        self.name_branch("task/c")
        for _ in range(2):
            result = self.check()
        for [reason] in (self.flags(result), self.published()):
            self.assertIn("task/c", reason)
            self.assertNotIn("task/b", reason)

    def test_a_corrected_refusal_is_retired_while_the_resume_waits_for_a_seat(self):
        self.refuse_branch()
        self.name_branch("task/a")
        with patch("fleet.loop.run.dispatch.dispatch_seat", return_value="waiting: no free seat"):
            for _ in range(2):
                result = self.check()
        self.assertEqual((self.starts(), self.flags(result), self.published()), ([], [], []))
