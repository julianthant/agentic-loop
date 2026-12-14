import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from unittest.mock import patch

from fleet.cli import main
from fleet.loop.run.inputs import TrackingError
from tests.loop.run.support import FakeTracking, MACHINE, REPO, row


class CardsTest(unittest.TestCase):
    def migrate(self, tracking):
        out, err = StringIO(), StringIO()
        with (patch("fleet.cli.ticket.tracking", return_value=[{"repository": REPO, "board": 5, "hosts": ["build-box"]}]),
              patch("fleet.cli.cards.TrackingClient", return_value=tracking),
              patch("fleet.cli.cards.load_machine", return_value=MACHINE),
              redirect_stdout(out), redirect_stderr(err)):
            code = main(["cards", "migrate", "--project", REPO])
        return code, out.getvalue(), err.getvalue()

    def test_migrate_reports_only_changes_and_repeats_without_writes(self):
        rows = [row(i, "In Progress") for i in range(1, 7)]
        rows[0]["labels"] = [{"name": "later"}, {"name": "keep"}, {"name": "kind:ui"}]
        rows[1]["round"] = {"state": "coding", "blocked": "Waiting on: build-box offline"}
        rows[2]["leases"] = [{"role": "reviewer"}]
        rows[3]["round"] = {"state": "landing", "blocked": None}
        rows[3]["card"]["step"] = {"text": "Waiting on: operator"}
        rows[3]["labels"] = [{"name": "wait:operator"}]
        rows[4]["leases"] = [{"role": "coder", "harness": {"confirmed_exit": True}}]
        rows[5]["state"] = "closed"
        tracking = FakeTracking(rows)
        code, out, err = self.migrate(tracking)
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(tracking.cards, [(1, "status", "Held"), (2, "status", "Waiting"),
                                          (3, "status", "Active"), (4, "status", "Active"), (5, "status", "Todo")])
        self.assertEqual({item["name"] for item in rows[0]["labels"]}, {"held", "keep", "tier:normal", "kind:backend"})
        self.assertNotIn({"name": "wait:operator"}, rows[3]["labels"])
        for text in ("#1", "Held", "+held", "-later", "wait:host", "Active", "Todo"):
            self.assertIn(text, out)
        self.assertNotIn("#6", out)
        tracking.cards.clear()
        with patch.object(tracking, "write_labels") as write:
            self.assertEqual(self.migrate(tracking), (0, "", ""))
            write.assert_not_called()
        self.assertEqual(tracking.cards, [])

    def test_missing_status_is_reported_and_does_not_prevent_other_tickets(self):
        tracking = FakeTracking([row(1) | {"labels": [{"name": "later"}]}, row(2, "Active")])
        write = tracking.write_card

        def refuse(repo, number, field, value):
            if number == 1:
                raise TrackingError("Unknown option Held")
            write(repo, number, field, value)

        tracking.write_card = refuse
        code, out, err = self.migrate(tracking)
        self.assertEqual(code, 1)
        self.assertIn("Unknown option Held", err)
        self.assertEqual(tracking.rows[0]["labels"], [{"name": "later"}])
        self.assertIn("#2", out)
