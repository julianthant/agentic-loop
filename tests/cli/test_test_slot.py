import io
import os
from contextlib import redirect_stderr, redirect_stdout
from unittest import TestCase
from unittest.mock import patch

from fleet.cli import main


class TestSlotCommandTest(TestCase):
    def test_full_host_reports_the_holder_and_returns_temporary_failure(self):
        env = {
            "FLEET_REPO": "team/project",
            "FLEET_ISSUE": "7",
            "FLEET_ROLE": "coder",
            "FLEET_DISPATCH_ID": "current",
            "ORCA_TERMINAL_HANDLE": "pane",
        }
        response = {"granted": False, "holders": [{"repository": "team/other", "issue": 8, "taken_at": 1}]}
        error = io.StringIO()
        with (patch.dict(os.environ, env, clear=True),
              patch("fleet.cli.test_slot.api", return_value=response),
              redirect_stdout(io.StringIO()), redirect_stderr(error)):
            result = main(["test-slot", "take", "--host", "wsl"])
        self.assertEqual(result, 75)
        self.assertIn("waiting:", error.getvalue())
        self.assertIn("team/other#8", error.getvalue())
