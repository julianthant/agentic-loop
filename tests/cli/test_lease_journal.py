import io
import json
import os
import tempfile
import unittest
import warnings
from contextlib import redirect_stderr, redirect_stdout
from email.message import Message
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

from fleet import journal
from fleet.cli import main
from fleet.orca.advisor import ADVISOR_MARKER
from fleet.store import LeaseSession, open_project

PROMPT = json.dumps({"hook_event_name": "UserPromptSubmit"})


class LeaseNoteTest(unittest.TestCase):
    def setUp(self):
        self.project = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.project / "roadmap" / "project.sqlite3"
        self.path.parent.mkdir()
        self.store = self.enterContext(open_project(self.path, clock=lambda: 1000))
        self.progress = self.project / "roadmap/tickets/42/progress.md"
        self.env = {"FLEET_DB": str(self.path), "FLEET_DISPATCH_ID": "current", "ORCA_TERMINAL_HANDLE": "pane-one",
                    "FLEET_REPO": "example/project", "FLEET_ISSUE": "42", "FLEET_ROLE": "coder",
                    "FLEET_PROJECT": str(self.project)}

    def open_lease(self, role="coder"):
        session = LeaseSession("current", "pane-one", "host-one", "seat-one", "route-one", "normal")
        self.store.open_lease(42, role, repository="example/project", stage="working", session=session)

    def fleet(self, *args, stdin="", **env):
        out, err = io.StringIO(), io.StringIO()
        with (patch.dict(os.environ, self.env | env, clear=True), patch("sys.stdin", io.StringIO(stdin)),
              redirect_stdout(out), redirect_stderr(err)):
            code = main(list(args))
        return code, out.getvalue() + err.getvalue()

    def test_a_note_renews_the_lease_and_appends_one_dated_journal_line(self):
        self.open_lease()
        self.assertEqual(self.fleet("lease", "update", "--note", "ruled out the cache; trying the index"), (0, ""))
        [line] = journal.entries(self.progress.read_text(encoding="utf-8"))
        self.assertRegex(line, r"^- \d{4}-\d{2}-\d{2} \d{2}:\d{2}Z ruled out the cache; trying the index$")
        self.assertGreater(self.store.list_leases()[0].updated_at, 1000)
        self.assertEqual(self.fleet("lease", "update", "--note", "ruled out the cache; trying the index"), (0, ""))
        self.assertEqual(len(journal.entries(self.progress.read_text(encoding="utf-8"))), 1)

    def test_a_renewal_without_a_note_writes_nothing(self):
        self.open_lease()
        self.assertEqual(self.fleet("lease", "update"), (0, ""))
        self.assertFalse(self.progress.exists())

    def test_only_a_coder_keeps_the_journal(self):
        self.open_lease("reviewer")
        code, output = self.fleet("lease", "update", "--note", "reading the diff", FLEET_ROLE="reviewer")
        self.assertEqual(code, 1)
        self.assertIn("coder", output)
        self.assertFalse(self.progress.exists())

    def test_the_hook_is_silent_for_a_session_without_a_lease(self):
        self.assertEqual(self.fleet("lease", "hook", stdin=PROMPT), (0, ""))

    def test_the_hook_is_silent_for_a_remote_session_without_a_lease(self):
        def missing(request, timeout):
            raise HTTPError(request.full_url, 404, "Not Found", Message(), io.BytesIO(b'{"error": "Unknown lease"}'))

        env = {"FLEET_DB": "", "FLEET_API_URL": "https://tracking.example", "FLEET_API_TOKEN": "token"}
        with patch("fleet.cli.track.urlopen", missing), warnings.catch_warnings():
            warnings.simplefilter("ignore", ResourceWarning)
            self.assertEqual(self.fleet("lease", "hook", stdin=PROMPT, **env), (0, ""))

    def test_the_hook_is_silent_in_a_read_only_advisor_checkout(self):
        (self.project / ADVISOR_MARKER).touch()
        with patch("pathlib.Path.cwd", return_value=self.project):
            self.assertEqual(self.fleet("lease", "hook", stdin=PROMPT, FLEET_ROLE=""), (0, ""))
            self.assertEqual(self.fleet("lease", "hook", stdin=PROMPT, FLEET_ROLE="advisor"), (0, ""))
