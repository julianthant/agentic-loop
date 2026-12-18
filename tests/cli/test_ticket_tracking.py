import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from fleet.cli import main
from fleet.github.client import GitHub
from fleet.github.tickets import TicketRefused

from .test_ticket import BODY, TIERS, TRACKING, PublicationGh


class TicketTrackingTest(unittest.TestCase):
    def publish(self, issues):
        reads = []

        def tracking(route, **query):
            reads.append((route, query))
            return issues(query) if route == "issues" else TRACKING[route]

        gh = PublicationGh()
        gh.brief, gh.role = BODY, "Task"
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "ticket.md"
        path.write_text(BODY, encoding="utf-8")
        out, err = io.StringIO(), io.StringIO()
        with (patch("fleet.cli.ticket.tracking", tracking),
              patch("fleet.cli.ticket.load_machine", lambda: {"tiers": TIERS}),
              patch("fleet.cli.ticket.GitHub", lambda: GitHub(gh)),
              redirect_stdout(out), redirect_stderr(err)):
            code = main(["ticket", "--project", "project", "--body-file", str(path)])
        return code, json.loads(out.getvalue()), err.getvalue(), reads

    def test_a_published_ticket_is_read_by_tracking_at_once(self):
        code, result, err, reads = self.publish(lambda query: {"data": {"number": query["number"]}})
        self.assertEqual((code, result, err), (0, {"number": 41, "url": "https://example.test/41"}, ""))
        self.assertEqual(reads[-1], ("issues", {"repo": "team/project", "number": 41}))

    def test_a_tracking_read_failure_keeps_the_published_result(self):
        def unavailable(_):
            raise TicketRefused("tracking API unavailable: refused")

        code, result, err, _ = self.publish(unavailable)
        self.assertEqual((code, result["number"]), (0, 41))
        self.assertIn("tracking has not read team/project#41", err)
