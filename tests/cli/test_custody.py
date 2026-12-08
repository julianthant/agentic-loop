import io
import os
from contextlib import redirect_stderr, redirect_stdout
from unittest import TestCase
from unittest.mock import patch

from fleet.cli import main

ENV = {"FLEET_REPO": "team/project", "FLEET_ISSUE": "7", "FLEET_ROLE": "coder",
       "FLEET_DISPATCH_ID": "current", "ORCA_TERMINAL_HANDLE": "pane"}


class CustodyCommandTest(TestCase):
    def test_queued_take_names_the_holder_and_position_and_returns_temporary_failure(self):
        error = io.StringIO()
        with (patch.dict(os.environ, ENV, clear=True),
              patch("fleet.cli.custody.api", return_value={"granted": False, "holder": 8, "position": 2}),
              redirect_stdout(io.StringIO()), redirect_stderr(error)):
            result = main(["custody", "take", "window"])
        self.assertEqual(result, 75)
        self.assertIn("team/project#8", error.getvalue())
        self.assertIn("number 2", error.getvalue())
        self.assertIn("End your turn", error.getvalue())

    def test_free_take_is_granted(self):
        with (patch.dict(os.environ, ENV, clear=True),
              patch("fleet.cli.custody.api", return_value={"granted": True, "holder": 7, "position": 0}),
              redirect_stdout(io.StringIO())):
            self.assertEqual(main(["custody", "take", "window"]), 0)
