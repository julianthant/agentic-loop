import io
import json
import os
from contextlib import redirect_stderr, redirect_stdout
from unittest import TestCase
from unittest.mock import patch

from fleet.cli import main
from fleet.store import LeaseSession, custody, open_project
from tests.cli.controls_support import REPO, ControlsCase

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


class CustodyControlTest(ControlsCase):
    def setUp(self):
        super().setUp()
        with open_project(self.database) as store:
            for issue in (7, 8, 9):
                owner = {"dispatch": f"ctx_{issue}", "terminal": f"pane-{issue}"}
                session = LeaseSession(**owner, host="mac", account="", route="agent/model/effort", tier="normal")
                store.open_lease(issue, "coder", repository=REPO, stage="Coding", session=session)
                custody.take(store, "window", issue, **owner)

    def line(self):
        with open_project(self.database) as store:
            listed = custody.listing(store, "window")
        return listed["holder"]["issue"], [row["issue"] for row in listed["queue"]]

    def check_requested(self):
        return self.accounts.check_state("loop")["pending"]

    def test_orchestrator_orders_the_queue(self):
        code, out, error = self.fleet("custody", "order", "window", "9")
        self.assertEqual((code, error), (0, ""))
        self.assertEqual([row["issue"] for row in json.loads(out)["queue"]], [9, 8])
        self.assertEqual(self.line(), (7, [9, 8]))

    def test_orchestrator_releases_a_holder_and_asks_for_a_loop_check(self):
        self.assertEqual(self.fleet("custody", "release", "window", "--issue", "7")[0], 0)
        self.assertEqual(self.line(), (8, [9]))
        self.assertTrue(self.check_requested())

    def test_orchestrator_refuses_to_release_a_holder_from_a_different_repo(self):
        code, _, error = self.fleet("custody", "release", "window", "--issue", "7", "--repo", "other/project")
        self.assertEqual(code, 1)
        self.assertIn("does not match", error)
        self.assertEqual(self.line(), (7, [8, 9]))
        self.assertFalse(self.check_requested())

    def test_orchestrator_accepts_an_explicit_repo_matching_the_selected_project(self):
        code, _, error = self.fleet("custody", "release", "window", "--issue", "7", "--repo", REPO.upper())
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(self.line(), (8, [9]))

    def test_workers_cannot_use_the_orchestrator_controls(self):
        for role, argv in (("coder", ("order", "window", "9")), ("reviewer", ("order", "window", "9")),
                           ("reviewer", ("release", "window", "--issue", "7"))):
            with self.subTest(role=role, argv=argv), patch.dict(os.environ, {"FLEET_ROLE": role}):
                code, _, error = self.fleet("custody", *argv)
                self.assertEqual(code, 1)
                self.assertIn("orchestrator", error)
        self.assertEqual(self.line(), (7, [8, 9]))

    def test_releasing_a_ticket_frees_its_hold_and_asks_for_a_loop_check(self):
        with patch("fleet.cli.release.GitHub", autospec=True):
            code, _, error = self.fleet("release", "7", "--reason", "Gone", "--request", "release-7")
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(self.line(), (8, [9]))
        self.assertTrue(self.check_requested())
