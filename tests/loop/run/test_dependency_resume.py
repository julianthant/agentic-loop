from .support import REPO, row
from .test_rounds import RoundCase


class DependencyResumeTest(RoundCase):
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
