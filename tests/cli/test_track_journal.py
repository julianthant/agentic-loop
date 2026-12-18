import io
import os
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from fleet import journal
from fleet.cli import main
from tests.cli.test_track import SESSION, FakeTracking


class TrackJournalTest(unittest.TestCase):
    def setUp(self):
        self.project = Path(self.enterContext(TemporaryDirectory()))
        self.progress = self.project / "roadmap/tickets/13/progress.md"

    def track(self, tracking, step="Waiting for CI on abc1234", **env):
        err = io.StringIO()
        with (patch.dict(os.environ, SESSION | {"FLEET_PROJECT": str(self.project)} | env, clear=True),
              patch("fleet.cli.track.urlopen", tracking), redirect_stderr(err)):
            code = main(["track", "--state", "CI running", "--step", step])
        return code, err.getvalue()

    def lines(self):
        return journal.entries(self.progress.read_text(encoding="utf-8"))

    def test_a_coder_track_appends_one_dated_journal_line_where_fleet_done_reads_progress(self):
        self.assertEqual(self.track(FakeTracking()), (0, ""))
        [line] = self.lines()
        self.assertRegex(line, r"^- \d{4}-\d{2}-\d{2} \d{2}:\d{2}Z CI running: Waiting for CI on abc1234$")

    def test_repeating_a_track_keeps_one_line_and_a_new_step_adds_one(self):
        self.track(FakeTracking())
        self.track(FakeTracking())
        self.track(FakeTracking(), step="CI green on abc1234")
        self.assertEqual([line.split("Z ", 1)[1] for line in self.lines()],
                         ["CI running: Waiting for CI on abc1234", "CI running: CI green on abc1234"])

    def test_the_journal_line_survives_an_unavailable_tracking_api(self):
        code, err = self.track(FakeTracking(refuse="leases"))
        self.assertEqual(code, 1)
        self.assertIn("HTTP 409", err)
        self.assertEqual(len(self.lines()), 1)

    def test_a_reviewer_writes_no_journal(self):
        self.assertEqual(self.track(FakeTracking(), FLEET_ROLE="reviewer"), (0, ""))
        self.assertFalse(self.progress.exists())
