from unittest import TestCase

from fleet.store import open_project, record_session_base
from tests.tracking.api import test_api


class LegacyReviewHTTPTest(TestCase):
    setUp = test_api.TrackingHTTPTest.setUp
    request = test_api.TrackingHTTPTest.request
    lease_sessions = test_api.TrackingHTTPTest.lease_sessions
    author = test_api.TrackingHTTPTest.author

    def test_legacy_base_must_match_the_oldest_recorded_session_on_open_and_replace(self):
        url = "/api/leases?repo=team/project&number=7"
        coder, reviewer = self.lease_sessions()
        base, head = "a" * 40, "b" * 40
        self.assertEqual(self.request(url, {"role": "coder", "action": "open", "stage": "Coding",
                                            "session": coder})[0], 200)
        with open_project(self.tracking.project("team/project").database) as store:
            self.assertTrue(record_session_base(store, 7, coder["dispatch"], base))

        opened = {"role": "reviewer", "action": "open", "stage": "Reviewing",
                  "session": reviewer, "commit": base, "legacy_base": base}
        self.assertEqual(self.request(url, opened | {"legacy_base": head})[0], 409)
        self.assertEqual(self.request(url, opened)[0], 200)
        self.assertEqual(self.author(base), base)

        successor = reviewer | {"dispatch": "successor", "terminal": "successor-terminal"}
        replaced = opened | {"action": "replace", "commit": head, "session": successor, "previously": 0,
                             "dispatch": reviewer["dispatch"], "terminal": reviewer["terminal"]}
        self.assertEqual(self.request(url, replaced | {"legacy_base": head})[0], 409)
        status, lease = self.request(url, replaced)
        self.assertEqual(status, 200)
        self.assertEqual((lease["session"], lease["commit"], lease["restarts"]), (successor, head, 1))
        self.assertEqual(self.author(head), base)
