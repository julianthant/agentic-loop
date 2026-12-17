from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from fleet.execution import apply_selection, edit
from fleet.loop.decide import decide
from fleet.loop.run.inputs import read_ticket
from fleet.loop.run.ticket_groups import attach_plans
from fleet.store import open_project, ticket_groups
from fleet.tracking.api import Project, Tracking
from fleet.tracking.api.attention import Questions, attention
from tests.test_ticket_plan import REPO, feature, issue, link
from tests.tracking.api.fakes import FakePoller


class TicketFeedTest(TestCase):
    def test_tracking_only_entries_do_not_create_duplicate_work(self):
        rows = {10: feature(), 11: issue(11, "[Auth] Add column"),
                14: issue(14, "Plan", contract={"record": "coordination"}),
                15: issue(15, "Old parent", type=None, sub_issues=[link(20, "CLOSED")]),
                16: feature() | {"number": 16, "state": "closed"}}
        attach_plans(REPO, rows)
        self.assertEqual({n: r["tracking_ticket"] for n, r in rows.items() if "tracking_ticket" in r},
                         {10: "feature", 14: "coordination", 15: "parent"})
        plans = apply_selection(rows.values(), (1, "running", {}))
        self.assertEqual(list(plans), [11])
        for number in (10, 14, 15):
            with self.assertRaises(ValueError):
                edit(plans, {"scope": "ticket", "number": number, "selected": True})
        self.assertEqual([c[0] for c in edit(plans, {"scope": "feature", "number": 10, "selected": True})], [11])

    def test_only_a_confirmed_closed_dependency_clears_a_wait(self):
        sources = FakePoller().snapshot(REPO)
        row = issue(11, "[Auth] Add field", leases=[], blocked_by=[link(4, "CLOSED")],
                    card={"status": {"name": "Blocked"}, "step": {"text": "Waiting for #4"}})

        def project(item, questions=None):
            return attention(item, REPO, questions or Questions(), sources, lambda key: None)

        current = project(row)
        self.assertEqual(current["resolved_wait"], {"closed": "#4", "remaining": ""})
        self.assertEqual(current["card"]["status"]["name"], "Blocked")
        attach_plans(REPO, {10: feature(), 11: current})
        self.assertEqual(current["fleet_ticket"]["status"], "ready")
        self.assertEqual([a.issue for a in decide([read_ticket(current)[0]], [], 0)], [11])
        for change in ({"blocked_by": []}, {"blocked_by": [link(4)]}, {"blocked_by_stale": True},
                       {"blocked_by": [link(4, "CLOSED"), link(5)]}, {"leases": [{"role": "coder"}]},
                       {"labels": [{"name": "later"}]}, {"labels": [{"name": "wait:operator"}]},
                       {"round": {"state": "coding"}}, {"waiting": {"questions": [{"id": "q"}]}}):
            with self.subTest(change=change):
                self.assertNotIn("resolved_wait", project(row | change))
        self.assertNotIn("resolved_wait", project(row, Questions(hold={"kind": "operator", "op": "approval"})))
        sources["issue_details"]["stale"] = True
        self.assertNotIn("resolved_wait", project(row))

    def test_cross_project_wait_preserves_separate_instructions(self):
        sources = FakePoller().snapshot(REPO)
        closed = link(4, "CLOSED", "sample/tools")
        step = "Waiting on: issue:4 in tools; cutover requires approval"
        row = issue(11, "[Auth] End session", leases=[], blocked_by=[closed],
                    card={"status": {"name": "Waiting"}, "step": {"text": step}})
        projected = attention(row, REPO, Questions(), sources, lambda key: "open")
        self.assertEqual(projected["resolved_wait"], {"closed": "sample/tools#4", "remaining": "cutover requires approval"})
        self.assertEqual(projected["attention"]["blockers"], [])
        attach_plans(REPO, {10: feature(), 11: projected})
        self.assertEqual(projected["fleet_ticket"]["status"], "held")
        for links in ([link(4, "CLOSED")], [closed, link(4, "CLOSED", "other/tools")]):
            self.assertNotIn("resolved_wait", attention(row | {"blocked_by": links}, REPO, Questions(), sources, lambda key: None))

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
        self.assertEqual(read_ticket(sample[1])[1].branch, ticket["branch"])
        self.assertIn("#11", read_ticket(sample[2])[0].start_problem)
        events = next(data for key, data in tracking.event_sources() if key == ("issues", REPO))
        self.assertEqual([row["fleet_ticket"] for row in events if "fleet_ticket" in row], [ticket])
        self.assertFalse(any("fleet_ticket" in row for row in rows))
        sources["issue_details"]["stale"] = True
        self.assertEqual(tracking.read("issues", REPO, None)["data"][1]["fleet_ticket"]["status"], "check")
        sources["issue_details"]["stale"] = False
        with open_project(root / "project.sqlite3") as store:
            ticket_groups.reserve(store, sample[1]["planned"])
        poller.issue = lambda repo, number, caller: (sources["issues"]["data"][number], sources["issue_details"]["data"][number])
        rows[2]["labels"] = []
        after = tracking.read("issues", REPO, None)["data"]
        self.assertEqual(after[1]["fleet_ticket"]["status"], "check")
        self.assertEqual(after[1]["fleet_ticket"]["issues"], [11, 12])
        self.assertNotIn("fleet_ticket", after[2])
        for number in (11, 12):
            single = tracking.issue(REPO, number, comments=False, fresh=True)["data"]
            self.assertEqual(single["assignment"], sample[1]["planned"])
