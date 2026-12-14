import json
import unittest
from pathlib import Path

from fleet.loop.decide import decide
from fleet.loop.run.inputs import read_ticket

FIXTURE = Path(__file__).resolve().parents[3] / "web" / "src" / "lib" / "next-up.fixture.json"


class NextUpFixtureTest(unittest.TestCase):
    def test_the_page_fixture_lists_the_loops_start_order(self):
        fixture = json.loads(FIXTURE.read_text())
        tickets = [read_ticket(row)[0] for row in fixture["rows"]]
        starts = [action.issue for action in decide(tickets, [], 0) if action.kind == "start"]
        self.assertEqual(starts, fixture["next"])


if __name__ == "__main__":
    unittest.main()
