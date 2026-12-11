import io
import json
import os
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from unittest import TestCase
from unittest.mock import patch

from fleet.cli import main
from fleet.store import LeaseSession, custody, open_project
from fleet.tracking.api import Project, Tracking, make_server
from tests.cli.controls_support import REPO, ControlsCase
from tests.tracking.api.test_custody import EXAMPLE, CustodyPoller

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
        output = io.StringIO()
        granted = {"granted": True, "holder": 7, "position": 0, "fresh": True,
                   "budget": 60, "elapsed": 0, "left": 60, "over": 0}
        with (patch.dict(os.environ, ENV, clear=True),
              patch("fleet.cli.custody.api", return_value=granted),
              redirect_stdout(output)):
            self.assertEqual(main(["custody", "take", "window"]), 0)
        self.assertIn("granted for 60 minutes", output.getvalue())

    def test_a_previous_grant_without_a_clock_stays_successful(self):
        output = io.StringIO()
        granted = {"granted": True, "holder": 7, "position": 0}
        with (patch.dict(os.environ, ENV, clear=True),
              patch("fleet.cli.custody.api", return_value=granted),
              redirect_stdout(output)):
            self.assertEqual(main(["custody", "take", "window"]), 0)
        text = output.getvalue()
        self.assertIn("unavailable", text)
        self.assertIn("window granted", text)


class CustodyBudgetCommandTest(TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        (root / "fleet.toml").write_text(EXAMPLE + '\n[custody.window]\nhost = "laptop"\n')
        (root / "roadmap").mkdir()
        self.root = root
        self.database = root / "roadmap" / "project.sqlite3"
        poller = CustodyPoller()
        poller.issues = {7: {"number": 7, "state": "open", "type": {"name": "Task"}}}
        self.enterContext(patch("fleet.config.machine.config_dir", return_value=root))
        tracking = Tracking({"team/project": Project(self.database)}, poller,
                            accounts_database=root / "accounts.sqlite3")
        server = self.enterContext(make_server(("127.0.0.1", 0), tracking))
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.env = {"FLEET_REPO": "team/project", "FLEET_ISSUE": "7", "FLEET_ROLE": "coder",
                    "FLEET_DISPATCH_ID": "ctx_7", "ORCA_TERMINAL_HANDLE": "pane-7",
                    "FLEET_API_URL": f"http://127.0.0.1:{server.server_port}"}
        owner = {"dispatch": "ctx_7", "terminal": "pane-7"}
        session = LeaseSession(**owner, host="mac", account="", route="agent/model/effort", tier="normal")
        with open_project(self.database) as store:
            store.open_lease(7, "coder", repository="team/project", stage="Coding", session=session)

    def take(self):
        output, error = io.StringIO(), io.StringIO()
        with patch.dict(os.environ, self.env, clear=True), redirect_stdout(output), redirect_stderr(error):
            code = main(["custody", "take", "window"])
        return code, output.getvalue(), error.getvalue()

    def age(self, seconds):
        with open_project(self.database) as store, store._transaction():
            store._connection.execute(
                "UPDATE custody SET since = ? WHERE resource = 'window' AND issue = 7 AND state = 'held'",
                (store._clock() - seconds,))

    def test_grant_and_repeat_take_show_the_shared_budget_and_the_clock(self):
        code, out, error = self.take()
        self.assertEqual((code, error), (0, ""))
        self.assertIn("60 minutes", out)
        self.age(2 * 60 + 30)
        code, out, error = self.take()
        self.assertEqual((code, error), (0, ""))
        self.assertIn("2 minutes elapsed", out)
        self.assertIn("58 minutes left", out)
        path = self.root / "fleet.toml"
        path.write_text(path.read_text() + "max_minutes = 15\n")
        self.age(0)
        code, out, error = self.take()
        self.assertEqual((code, error), (0, ""))
        self.assertIn("15 minutes", out)
        self.age(18 * 60 + 30)
        code, out, error = self.take()
        self.assertEqual((code, error), (0, ""))
        self.assertIn("18 minutes elapsed", out)
        self.assertIn("3 minutes over", out)

    def test_a_repeat_before_a_full_minute_prints_the_clock_and_past_the_budget_prints_over(self):
        code, out, error = self.take()
        self.assertEqual((code, error), (0, ""))
        self.assertIn("granted for 60 minutes", out)
        self.age(30)
        code, out, error = self.take()
        self.assertEqual((code, error), (0, ""))
        self.assertNotIn("granted for", out)
        self.assertIn("0 minutes elapsed", out)
        self.assertIn("60 minutes left", out)
        self.age(60 * 60 + 30)
        code, out, error = self.take()
        self.assertEqual((code, error), (0, ""))
        self.assertIn("minutes over", out)
        self.assertNotIn("minutes left", out)

    def test_a_half_minute_budget_is_over_at_expiry(self):
        path = self.root / "fleet.toml"
        path.write_text(path.read_text() + "max_minutes = 0.5\n")
        code, out, error = self.take()
        self.assertEqual((code, error), (0, ""))
        self.assertIn("granted for 0.5 minutes", out)
        self.age(30)
        code, out, error = self.take()
        self.assertEqual((code, error), (0, ""))
        self.assertIn("minutes over", out)
        self.assertNotIn("minutes left", out)
        self.assertNotIn("granted for", out)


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
