from pathlib import Path

from fleet.store import DecisionsStore, custody, open_project
from tests.loop.run.support import LoopCase, row


class CustodyBudgetTest(LoopCase):
    def setUp(self):
        super().setUp()
        self.tracking.rows = [row(issue, "In Progress") for issue in (1, 2, 3)]
        for issue in (1, 2, 3):
            self.open_lease(age=0, issue=issue)
        self.sessions = {lease.issue: lease.session for lease in self.leases()}
        for issue in (1, 2, 3):
            self.hold(issue)

    def hold(self, issue):
        session = self.sessions[issue]
        with open_project(self.project.database, clock=self.clock) as store:
            custody.take(store, "window", issue, dispatch=session.dispatch, terminal=session.terminal)

    def release(self, issue):
        session = self.sessions[issue]
        with open_project(self.project.database, clock=self.clock) as store:
            custody.release(store, "window", issue, dispatch=session.dispatch, terminal=session.terminal)

    def line(self):
        with open_project(self.project.database) as store:
            listed = custody.listing(store, "window")
        return listed["holder"]["issue"], [row["issue"] for row in listed["queue"]]

    def limit(self, extra=""):
        example = Path(__file__).resolve().parents[3] / "docs" / "config" / "fleet.toml"
        (self.dir / "fleet.toml").write_text(example.read_text() + f'\n[custody.window]\nhost = "laptop"\n{extra}')

    def bodies(self):
        return [fields["body"] for name, fields in self.orcas["mac"].calls if name == "send_mail"]

    def warnings(self):
        return [body for body in self.bodies() if "fleet ask" in body]

    def set_since(self, issue, since):
        with open_project(self.project.database) as store, store._transaction():
            store._connection.execute(
                "UPDATE custody SET since = ? WHERE resource = 'window' AND issue = ? AND state = 'held'",
                (since, issue))

    def decisions(self):
        return [flag for flag in self.check()["decisions"] if flag["condition"] == "custody:window"]

    def listed(self):
        return [item.subject for item in DecisionsStore(self.accounts.path).list_decisions() if "window" in item.subject]

    def test_grant_mail_names_the_budget_and_still_says_to_take_before_use(self):
        self.limit()
        self.release(1)
        self.check()
        body = self.bodies()[-1]
        self.assertIn("60", body)
        self.assertIn("fleet custody take window", body)
        self.assertIn("granted", body)
        self.limit("max_minutes = 15\n")
        self.release(2)
        self.check()
        body = self.bodies()[-1]
        self.assertIn("15", body)
        self.assertNotIn("60", body)
        self.assertIn("fleet custody take window", body)
        self.assertIn("granted", body)

    def test_pre_budget_warning_is_mailed_once_per_hold(self):
        self.limit("max_minutes = 5\n")
        self.clock.now += 3 * 60
        self.check()
        self.assertEqual(self.warnings(), [])
        self.clock.now += 60
        self.check()
        self.check()
        self.assertEqual(len(self.warnings()), 1)
        self.assertIn("fleet custody release", self.warnings()[0])
        self.assertIn("fleet ask", self.warnings()[0])
        self.release(1)
        self.set_since(2, self.clock.now)
        self.check()
        self.assertEqual(len(self.warnings()), 1)
        self.set_since(2, self.clock.now - 4 * 60)
        self.check()
        self.check()
        self.assertEqual(len(self.warnings()), 2)

    def test_overdue_decision_names_elapsed_time_and_the_budget_and_keeps_the_hold(self):
        self.limit("max_minutes = 5\n")
        self.clock.now += 299
        self.assertEqual(self.decisions(), [])
        self.clock.now += 121
        flags = self.decisions()
        self.assertEqual([flag["issue"] for flag in flags], [1])
        self.assertIn("7 minutes", flags[0]["reason"])
        self.assertIn("5 minute budget", flags[0]["reason"])
        self.assertEqual(self.line(), (1, [2, 3]))
        self.assertEqual(len(self.listed()), 1)
