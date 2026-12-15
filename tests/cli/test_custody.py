import io
import json
import os
from contextlib import redirect_stderr, redirect_stdout
from hashlib import sha256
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
from tests.config import write_workflows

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
        write_workflows(root, "release.yml")
        (root / "fleet.toml").write_text(EXAMPLE + '\n[custody.window]\nhost = "laptop"\n')
        (root / "roadmap").mkdir()
        self.root = root
        self.database = root / "roadmap" / "project.sqlite3"
        poller = CustodyPoller()
        poller.issues = {issue: {"number": issue, "state": "open", "type": {"name": "Task"}} for issue in (7, 8)}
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

    def take(self, action="take"):
        output, error = io.StringIO(), io.StringIO()
        with patch.dict(os.environ, self.env, clear=True), redirect_stdout(output), redirect_stderr(error):
            code = main(["custody", action, "window"])
        return code, output.getvalue(), error.getvalue()

    def test_started_requires_a_current_grant_and_is_safe_to_repeat(self):
        code, _, error = self.take("started")
        self.assertEqual(code, 1)
        self.assertIn("does not hold", error)
        self.assertEqual(self.take()[0], 0)
        with patch.dict(self.env, {"FLEET_DISPATCH_ID": "old-coder"}):
            code, _, error = self.take("started")
        self.assertEqual(code, 1)
        self.assertIn("does not own the lease", error)
        self.assertEqual(self.take("started"), (0, "window measurement started\n", ""))
        self.assertEqual(self.take("started"), (0, "window measurement started\n", ""))

    def test_quiet_grant_tells_the_holder_to_mark_measurement_start(self):
        path = self.root / "fleet.toml"
        path.write_text(path.read_text() + "quiet_start = true\n")
        code, output, error = self.take()
        self.assertEqual((code, error), (0, ""))
        self.assertIn("Run fleet custody started window when measurement begins.", output)
        self.assertIn("Run fleet custody release window when done.", output)

    def test_release_grant_explains_when_starts_resume(self):
        with (self.root / "fleet.toml").open("a") as config:
            config.write('quiet_start = "release"\n')
        code, output, error = self.take()
        self.assertEqual((code, error), (0, ""))
        self.assertIn("until release or budget expiry", output)
        self.assertNotIn("custody started", output)
        self.assertIn("Run fleet custody release window when done.", output)

    def pin(self, seconds, issue=7):
        moment = 1_700_000_000.0
        real = open_project

        def opened(path, *, clock=None, accounts=None):
            return real(path, clock=lambda: moment, accounts=accounts)

        self.enterContext(patch("fleet.tracking.api.custody.open_project", opened))
        with real(self.database) as store, store._transaction():
            store._connection.execute(
                "UPDATE custody SET since = ? WHERE resource = 'window' AND issue = ? AND state = 'held'",
                (moment - seconds, issue))

    def test_grant_and_repeat_take_show_the_shared_budget_and_the_clock(self):
        code, out, error = self.take()
        self.assertEqual((code, error), (0, ""))
        self.assertIn("60 minutes", out)
        self.assertEqual(out, "window granted for 60 minutes. Run fleet custody release window when done.\n")
        self.pin(2 * 60 + 30)
        code, out, error = self.take()
        self.assertEqual((code, error), (0, ""))
        self.assertIn("2.5 minutes elapsed", out)
        self.assertIn("57.5 minutes left", out)
        path = self.root / "fleet.toml"
        path.write_text(path.read_text() + "max_minutes = 15\n")
        self.pin(0)
        code, out, error = self.take()
        self.assertEqual((code, error), (0, ""))
        self.assertIn("15 minutes", out)
        self.pin(18 * 60 + 30)
        code, out, error = self.take()
        self.assertEqual((code, error), (0, ""))
        self.assertIn("18.5 minutes elapsed", out)
        self.assertIn("3.5 minutes over", out)

    def test_a_repeat_before_a_full_minute_prints_the_clock_and_past_the_budget_prints_over(self):
        code, out, error = self.take()
        self.assertEqual((code, error), (0, ""))
        self.assertIn("granted for 60 minutes", out)
        self.pin(30)
        code, out, error = self.take()
        self.assertEqual((code, error), (0, ""))
        self.assertNotIn("granted for", out)
        self.assertIn("0.5 minutes elapsed", out)
        self.assertIn("59.5 minutes left", out)
        self.pin(60 * 60 + 30)
        code, out, error = self.take()
        self.assertEqual((code, error), (0, ""))
        self.assertIn("minutes over", out)
        self.assertNotIn("minutes left", out)

    def test_a_fractional_budget_is_over_at_expiry(self):
        path = self.root / "fleet.toml"
        path.write_text(path.read_text() + "max_minutes = 1.5\n")
        code, out, error = self.take()
        self.assertEqual((code, error), (0, ""))
        self.assertIn("granted for 1.5 minutes", out)
        self.pin(89)
        code, out, error = self.take()
        self.assertEqual((code, error), (0, ""))
        self.assertIn("minutes elapsed", out)
        self.assertIn("minutes left", out)
        self.assertNotIn("0 minutes elapsed", out)
        self.assertNotIn("1.5 minutes left", out)
        self.pin(90)
        code, out, error = self.take()
        self.assertEqual((code, error), (0, ""))
        self.assertIn("minutes over", out)
        self.assertNotIn("minutes left", out)
        self.assertNotIn("granted for", out)

    def test_an_aged_promotion_confirms_the_grant_and_shows_the_clock(self):
        owner = {"dispatch": "ctx_8", "terminal": "pane-8"}
        session = LeaseSession(**owner, host="mac", account="", route="agent/model/effort", tier="normal")
        with open_project(self.database) as store:
            store.open_lease(8, "coder", repository="team/project", stage="Coding", session=session)
            custody.take(store, "window", 7, dispatch="ctx_7", terminal="pane-7")
            custody.take(store, "window", 8, **owner)
            custody.release(store, "window", 7, dispatch="ctx_7", terminal="pane-7")
        self.pin(20, issue=8)
        output, error = io.StringIO(), io.StringIO()
        env = {**self.env, "FLEET_ISSUE": "8", "FLEET_DISPATCH_ID": "ctx_8", "ORCA_TERMINAL_HANDLE": "pane-8"}
        with patch.dict(os.environ, env, clear=True), redirect_stdout(output), redirect_stderr(error):
            code = main(["custody", "take", "window"])
        self.assertEqual((code, error.getvalue()), (0, ""))
        text = output.getvalue()
        self.assertIn("granted for 60 minutes", text)
        self.assertIn("minutes elapsed", text)
        self.assertNotIn("0 minutes elapsed", text)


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


class OperatorCustodyTest(ControlsCase):
    def setUp(self):
        super().setUp()
        with (self.root / "fleet.toml").open("a") as config:
            config.write('\n[custody.window]\nhost = "mac"\n')

        tracking = Tracking({REPO: Project(self.database)}, CustodyPoller(), accounts_database=self.accounts.path)
        server = self.enterContext(make_server(("127.0.0.1", 0), tracking, token="shared",
                                               operator_digest=sha256(b"private").hexdigest()))
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.enterContext(patch.dict(os.environ, {
            "FLEET_API_URL": f"http://127.0.0.1:{server.server_port}",
            "FLEET_API_TOKEN": "shared", "FLEET_OPERATOR_TOKEN": "private",
        }))

    def test_operator_in_another_checkout_queues_on_the_served_database(self):
        session = LeaseSession(dispatch="ctx_7", terminal="pane", host="mac", account="",
                               route="agent/model/effort", tier="normal")
        with open_project(self.database) as store:
            store.open_lease(7, "coder", repository=REPO, stage="Coding", session=session)
            custody.take(store, "window", 7, dispatch="ctx_7", terminal="pane")
        other = self.root.parent / "other"
        other.mkdir()
        write_workflows(other, "release.yml")
        for name in ("fleet.toml", ".gitignore"):
            (other / name).write_text((self.root / name).read_text())
        with patch.object(self, "root", other):
            self.assertEqual(self.fleet("custody", "take", "window", "--operator", "--reason", "profile")[0], 75)
            self.assertEqual(self.fleet("custody", "release", "window", "--operator")[0], 1)
            with open_project(self.database) as store:
                line = custody.listing(store, "window")
                self.assertEqual(line["holder"]["issue"], 7)
                self.assertEqual(line["queue"][0]["owner"], "operator")
                custody.release(store, "window", 7, dispatch="ctx_7", terminal="pane")
            self.assertEqual(self.fleet("custody", "release", "window", "--operator")[0], 0)
            with open_project(self.database) as store:
                self.assertIsNone(custody.listing(store, "window")["holder"])

    def test_operator_started_ends_quiet_start_and_keeps_the_grant(self):
        with (self.root / "fleet.toml").open("a") as config:
            config.write("quiet_start = true\n")
        started = ("custody", "started", "window", "--operator")
        self.assertEqual(self.fleet(*started)[0], 1)
        code, out, _ = self.fleet("custody", "take", "window", "--operator", "--reason", "profile")
        self.assertEqual(code, 0)
        self.assertIn("started window --operator", out)
        with open_project(self.database) as store:
            self.assertEqual(custody.unstarted(store, 0), {"window"})
            self.assertEqual(self.fleet(*started)[0], 0)
            self.assertEqual(self.fleet(*started)[0], 0)
            self.assertEqual(custody.unstarted(store, 0), set())
            self.assertEqual(custody.listing(store, "window")["holder"]["owner"], "operator")

    def test_operator_takes_without_a_lease_and_releases_to_the_waiting_coder(self):
        self.assertEqual(self.leases(), [])
        code, out, error = self.fleet("custody", "take", "window", "--operator", "--reason", "profile")
        self.assertEqual((code, error), (0, ""))
        self.assertIn("release window --operator", out)
        self.assertEqual(self.leases(), [])
        session = LeaseSession(dispatch="ctx_7", terminal="pane", host="mac", account="",
                               route="agent/model/effort", tier="normal")
        with open_project(self.database) as store:
            store.open_lease(7, "coder", repository=REPO, stage="Coding", session=session)
            self.assertEqual(custody.take(store, "window", 7, dispatch="ctx_7", terminal="pane")["position"], 1)
        self.assertEqual(self.fleet("custody", "release", "window", "--operator")[0], 0)
        with open_project(self.database) as store:
            self.assertEqual(custody.listing(store, "window")["holder"]["issue"], 7)

    def test_operator_requires_a_reason_and_coder_still_requires_a_session(self):
        code, _, error = self.fleet("custody", "take", "window")
        self.assertEqual(code, 1)
        self.assertIn("a coder session is required", error)
        for flags in ([], ["--reason", "  "]):
            self.assertEqual(self.fleet("custody", "take", "window", "--operator", *flags)[0], 1)
        for role in ("coder", "reviewer", "advisor"):
            with patch.dict(os.environ, {"FLEET_ROLE": role}):
                self.assertEqual(self.fleet("custody", "take", "window", "--operator", "--reason", "x")[0], 1)
        with open_project(self.database) as store:
            self.assertIsNone(custody.listing(store, "window")["holder"])

    def test_operator_waits_for_a_live_coder_and_confirms_promotion(self):
        session = LeaseSession(dispatch="ctx_7", terminal="pane", host="mac", account="",
                               route="agent/model/effort", tier="normal")
        with open_project(self.database) as store:
            store.open_lease(7, "coder", repository=REPO, stage="Coding", session=session)
            custody.take(store, "window", 7, dispatch="ctx_7", terminal="pane")
        command = ("custody", "take", "window", "--operator", "--reason", "profile")
        code, _, error = self.fleet(*command)
        self.assertEqual(code, 75)
        self.assertIn(f"{REPO}#7", error)
        self.assertIn("number 1", error)
        self.assertEqual(self.fleet("custody", "release", "window", "--issue", "7")[0], 0)
        self.assertEqual(self.fleet(*command)[0], 0)
