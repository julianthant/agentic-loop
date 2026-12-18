from time import time
from unittest import TestCase

from fleet.store.decisions import Decision, DecisionsStore
from fleet.tracking.api.health import health
from fleet.tracking.supervise.code import CODE_ROOT, checkout_head, record_loop_start
from tests.tracking.api import test_health


class HealthAlertsTest(TestCase):
    setUp = test_health.HealthTest.setUp

    def named(self, name):
        return [row for row in health(self.tracking, False)["checks"] if row["name"] == name]

    def test_red_release_ci_is_a_health_problem(self):
        self.assertEqual(self.named("Release CI"), [])
        self.tracking.accounts.record_check("release_ci", {"checked_at": 1, "pulls": [], "red": [
            {"repository": "example-org/example-app", "branch": "staging", "run": 9, "conclusion": "failure",
             "url": "https://ci/9"}]})
        [check] = self.named("Release CI")
        self.assertEqual((check["status"], check["group"]), ("degraded", "GitHub"))
        self.assertIn("staging", check["detail"])
        self.assertIn("https://ci/9", check["detail"])

    def test_a_failed_loop_start_is_a_health_problem(self):
        head = checkout_head(CODE_ROOT)
        if head is None:
            self.skipTest("the code root is not a git checkout")
        record_loop_start(self.tracking.accounts, CODE_ROOT, head)
        self.tracking.accounts.record_check(f"loop_start:{head}", {
            "checked_at": time(), "target": head, "outcome": "failed", "error": "ImportError: boom"})
        [check] = self.named("Loop start")
        self.assertEqual((check["status"], check["group"]), ("critical", "Loop"))
        self.assertIn("ImportError: boom", check["detail"])

    def test_a_failed_ticket_is_a_ticket_alert_not_a_health_problem(self):
        before = health(self.tracking, False)["status"]
        DecisionsStore(self.tracking.accounts.path).sync_backstop(test_health.REPO, [Decision(
            "failed-4", "stuck", test_health.REPO, "#4 ends the ticket as failed",
            f"https://github.com/{test_health.REPO}/issues/4", 1)])
        body = health(self.tracking, False)
        self.assertEqual(body["status"], before)
        self.assertEqual([(row["name"], row["group"]) for row in body["alerts"]], [("Stuck tickets", "Tickets")])
