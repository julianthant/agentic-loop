from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from fleet.tracking.api import Project, Tracking
from tests.test_ticket_plan import REPO, feature, issue
from tests.tracking.api.fakes import FakePoller


class TicketFeedTest(TestCase):
    def test_poll_and_live_events_share_one_plan_without_modifying_the_source(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        poller = FakePoller()
        sources = poller.snapshot(REPO)
        rows = [feature(), issue(11, "[DB] Add column", batch="verify"), issue(12, "[Auth] Check code", batch="verify")]
        sources["issues"]["data"] = {row["number"]: row for row in rows}
        sources["issue_details"]["data"] = {
            row["number"]: {"cards": [{"id": str(row["number"]), "status": {"name": "Todo"}}]} for row in rows
        }
        poller.snapshot = lambda repo: sources
        tracking = Tracking({REPO: Project(root / "project.sqlite3")}, poller)
        sample = tracking.read("issues", REPO, None)["data"]
        [ticket] = [row["fleet_ticket"] for row in sample if "fleet_ticket" in row]
        self.assertEqual(ticket["issues"], [11, 12])
        self.assertEqual(ticket["status"], "ready")
        events = next(data for key, data in tracking.event_sources() if key == ("issues", REPO))
        self.assertEqual([row["fleet_ticket"] for row in events if "fleet_ticket" in row], [ticket])
        self.assertFalse(any("fleet_ticket" in row for row in rows))
        sources["issue_details"]["stale"] = True
        self.assertEqual(tracking.read("issues", REPO, None)["data"][1]["fleet_ticket"]["status"], "check")
