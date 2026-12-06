import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

from fleet.cli import main
from fleet.store import LeaseSession, open_project


class LeaseCommandTest(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(directory) / "project.sqlite3"
        self.store = self.enterContext(open_project(self.path, clock=lambda: 1000))
        self.env = {
            "FLEET_DB": str(self.path),
            "FLEET_DISPATCH_ID": "current",
            "ORCA_TERMINAL_HANDLE": "pane-one",
        }

    def add_leases(self):
        for role, dispatch in (("coder", "current"), ("reviewer", "different")):
            session = LeaseSession(dispatch, "pane-one", "host-one", "seat-one", "route-one", "normal")
            self.store.open_lease(42, role, repository="example/project", stage="working", session=session)
            self.store.mark_prompted(42, role)

    def invoke(self, args, **env):
        output = io.StringIO()
        with patch.dict(os.environ, self.env | env, clear=True), redirect_stderr(output):
            result = main(["lease", "update", *args])
        return result, output.getvalue()

    def test_updates_explicit_issue_and_role(self):
        self.add_leases()
        result, error = self.invoke(
            ["--db", str(self.path), "--issue", "42", "--role", "coder"],
            FLEET_DB="unused.sqlite3", FLEET_ISSUE="41", FLEET_ROLE="reviewer",
        )

        self.assertEqual((result, error), (0, ""))
        coder, reviewer = self.store.list_leases()
        self.assertGreater(coder.updated_at, 1000)
        self.assertIsNone(coder.prompted_at)
        self.assertEqual((reviewer.updated_at, reviewer.prompted_at), (1000, 1000))

    def test_updates_issue_and_role_from_environment(self):
        self.add_leases()

        self.assertEqual(self.invoke([], FLEET_ISSUE="42", FLEET_ROLE="coder"), (0, ""))
        self.assertGreater(self.store.list_leases()[0].updated_at, 1000)

    def test_tool_hook_event_records_its_deadline_on_the_owned_lease(self):
        self.add_leases()
        event = {"kind": "tool-start", "id": "long-tool", "timeout": 3600}
        self.assertEqual(self.invoke(["--event", json.dumps(event)], FLEET_ISSUE="42", FLEET_ROLE="coder"), (0, ""))
        coder, reviewer = self.store.list_leases()
        self.assertEqual(coder.harness["turn"]["tools"], {"long-tool": coder.updated_at + 3600})
        self.assertIsNone(reviewer.harness)

    def test_remote_heartbeat_posts_the_owner_without_opening_local_sqlite(self):
        self.add_leases()
        with patch("fleet.cli.track.urlopen") as open_url:
            open_url.return_value.__enter__.return_value = io.StringIO("{}")
            result = self.invoke(
                [], FLEET_DB="", FLEET_REPO="example/project", FLEET_ISSUE="42", FLEET_ROLE="coder",
                FLEET_API_URL="https://tracking.example", FLEET_API_TOKEN="test-token",
            )
        self.assertEqual(result, (0, ""))
        request = open_url.call_args.args[0]
        self.assertEqual(request.full_url, "https://tracking.example/api/leases?repo=example%2Fproject&number=42")
        self.assertEqual(request.get_header("Authorization"), "Bearer test-token")
        self.assertEqual(json.loads(request.data), {
            "action": "update", "role": "coder", "dispatch": "current", "terminal": "pane-one",
        })
        self.assertEqual(self.store.list_leases()[0].updated_at, 1000)

    def test_missing_lease_returns_nonzero_with_plain_error(self):
        result, error = self.invoke(["--issue", "42", "--role", "reviewer"])

        self.assertNotEqual(result, 0)
        self.assertEqual(error, "No lease for issue 42 (reviewer).\n")

    def test_other_role_cannot_be_refreshed_by_selecting_its_row(self):
        self.add_leases()
        result, error = self.invoke(["--issue", "42", "--role", "reviewer"])

        self.assertNotEqual(result, 0)
        self.assertEqual(error, "Current session does not own the lease for issue 42 (reviewer).\n")
        self.assertEqual(self.store.list_leases()[1].updated_at, 1000)
