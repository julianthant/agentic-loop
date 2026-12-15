from urllib.parse import quote

from fleet.loop.run.inputs import TrackingClient

from .support import REPO, LoopCase
from .test_sample_retry import Script, envelope


class BlockerReadinessTest(LoopCase):
    def test_a_fresh_open_blocker_prevents_start_on_a_stale_poll(self):
        polled = self.tracking.rows[0]
        fresh = polled | {"blocked_by": [{"number": 3, "state": "OPEN"}]}
        reads = []

        def open_issue(request, timeout):
            use_poll = request.get_header("X-fleet-caller") == "loop"
            reads.append((request.full_url, use_poll))
            return Script([envelope(polled if use_poll else fresh)])(request, timeout)

        client = TrackingClient(self.tracking.url, opener=open_issue)
        self.tracking.fresh_issue = client.fresh_issue
        self.tracking.start_issue = client.start_issue

        [action] = self.check()["actions"]
        self.assertEqual((action["issue"], action["kind"]), (1, "start"))
        url = f"{self.tracking.url}/api/issues?repo={quote(REPO, safe='')}&number=1&fresh=1"
        self.assertEqual(reads, [(url, False)])
        self.assertEqual((self.orcas["mac"].workers, self.leases(), self.tracking.cards), ([], [], []))

    def test_a_ticket_with_no_blockers_starts(self):
        self.tracking.rows[0]["body"] += "\nBlocked by: none"

        self.assertTrue(self.started(issue=1))
