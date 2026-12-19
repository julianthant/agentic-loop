import json
import os
from collections import Counter
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from time import time
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from fleet.cli import main
from fleet.cli.health import roadmap
from fleet.cli.track import TrackingError
from fleet.orca.processes import counts
from fleet.store import open_project
from fleet.tracking.api import Project, Tracking, make_server
from fleet.tracking.api.health import GROUPS, check, health, loop_checks, pull_checks, report, worker_checks

from .fakes import FakePoller
from .test_worker_settings import CONFIG, REPO


class HealthTest(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {"FLEET_CONFIG_DIR": str(self.root), "FLEET_API_TOKEN": "private"}))
        self.config = self.root / "config.toml"
        self.config.write_text(CONFIG)
        self.database = self.root / "project.sqlite3"
        with open_project(self.database):
            pass
        self.poller = FakePoller()
        self.budget = {"rest": {"available": 12}, "graphql": {"available": 42}}
        self.poller.status = lambda: self.budget
        self.tracking = Tracking({REPO: Project(self.database)}, self.poller, accounts_database=self.root / "accounts.sqlite3")
        self.tracking.accounts.record_check("loop", {"checked_at": 10, "config_error": "old error"})
        self.processes = Counter(serve=1)
        self.enterContext(patch("fleet.tracking.api.health.counts", return_value=self.processes))

    def test_parked_ignores_historical_failures_and_never_requests_a_check(self):
        before = self.tracking.accounts.check_state("loop")
        body = health(self.tracking, True)
        self.assertEqual(body["status"], "healthy", body)
        self.assertEqual(body["projects"], [{"repository": REPO, "mode": "paused", "selected": 0}])
        self.assertIn("Intentionally disabled", str(body))
        self.assertNotIn("secret-identity", str(body))
        self.assertEqual(before, self.tracking.accounts.check_state("loop"))
        self.assertEqual(health(self.tracking, False)["status"], "critical")

    def test_roadmap_only_flags_unexpected_loops_and_duplicate_servers(self):
        self.processes.update(loop=1)
        self.assertEqual(health(self.tracking, True)["status"], "critical")
        self.assertEqual(health(self.tracking, True, fleet=False)["status"], "healthy")
        self.processes.update(serve=1)
        self.assertEqual(health(self.tracking, True, fleet=False)["status"], "critical")

    def test_invalid_settings_and_missing_or_damaged_databases_are_never_repaired(self):
        self.config.write_text("invalid !")
        self.assertEqual(health(self.tracking, True)["status"], "critical")
        self.config.write_text(CONFIG)
        self.database.unlink()
        self.assertEqual(health(self.tracking, True)["status"], "critical")
        self.assertFalse(self.database.exists())
        self.database.write_bytes(b"damaged")
        self.assertEqual(health(self.tracking, True)["status"], "critical")
        self.assertEqual(self.database.read_bytes(), b"damaged")

    def test_stale_sources_and_budget_backoff_are_degraded(self):
        self.budget["rest"]["available"] = 0
        self.assertEqual(health(self.tracking, True)["status"], "degraded")
        self.budget["rest"]["available"] = 42
        self.poller.sources = lambda repo: {"issues": {"stale": True, "error": "private diagnostics"}}
        body = health(self.tracking, True)
        self.assertEqual(body["status"], "degraded")
        self.assertNotIn("private diagnostics", str(body))
        self.assertIn(REPO, str(body))

    def test_cli_and_dashboard_share_the_authenticated_read_only_report(self):
        server = self.enterContext(make_server(("127.0.0.1", 0), self.tracking, token="private", roadmap_only=True))
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        endpoint = f"http://127.0.0.1:{server.server_port}"
        self.enterContext(patch.dict(os.environ, {"FLEET_API_URL": endpoint}))
        for path, data, headers, status in [
                ("health", None, {}, 401), ("health?repo=wrong", None, {"Authorization": "Bearer private"}, 400),
                ("health", b"{}", {"Authorization": "Bearer private"}, 403)]:
            with self.assertRaises(HTTPError) as caught:
                urlopen(Request(f"{endpoint}/api/{path}", data, headers), timeout=4)
            self.assertEqual(caught.exception.code, status)
            caught.exception.close()
        for entry, scope in [(main, "fleet"), (roadmap, "roadmap")]:
            with redirect_stdout(StringIO()) as out:
                self.assertEqual(entry(["health", "--json"]), 0, out.getvalue())
            report = json.loads(out.getvalue())
            self.assertEqual(report["scope"], scope)
            self.assertEqual(bool(report["projects"]), scope == "fleet")
            with redirect_stdout(StringIO()) as out:
                self.assertEqual(entry(["health", "--verbose"]), 0)
            self.assertIn("GraphQL", out.getvalue())
        self.budget["rest"]["available"] = 0
        with redirect_stdout(StringIO()) as out:
            self.assertEqual(main(["health"]), 1)
        self.assertIn("DEGRADED", out.getvalue())

    def test_unreachable_or_malformed_responses_fail_closed_without_showing_secrets(self):
        for value in [TrackingError("secret"), {"status": "healthy"}, None]:
            with patch("fleet.cli.health.api", side_effect=[value]), redirect_stdout(StringIO()) as out:
                self.assertEqual(main(["health", "--json"]), 2)
            self.assertEqual(json.loads(out.getvalue())["status"], "critical")
            self.assertNotIn("secret", out.getvalue())

    def test_heartbeat_boundary_and_failed_handoffs(self):
        check = {"checked_at": 100, "paused": True}
        self.assertEqual(list(loop_checks(check, False, 220))[0]["status"], "healthy")
        self.assertEqual(list(loop_checks(check, False, 221))[0]["status"], "critical")
        check["actions"] = [{"kind": "handoff", "repository": REPO, "issue": 4, "state": "failed: confidential"}]
        result = list(loop_checks(check, False, 101))
        self.assertEqual(result[-1]["status"], "degraded")
        self.assertNotIn("confidential", str(result))

    def test_an_unserved_model_names_the_account_and_the_model_it_ran(self):
        held = {"host": "mac", "agent": "codex", "account": "acct", "model": "gpt-astra", "session_model": "gpt-terra",
                "role": "reviewer", "issue": 4}
        [row] = [row for row in loop_checks({"checked_at": 100, "unserved_models": [held]}, False, 101)
                 if row["name"] == "Unserved model"]
        self.assertEqual((row["status"], row["group"]), ("degraded", "Accounts"))
        self.assertEqual(row["detail"], "codex acct on mac does not serve gpt-astra: its reviewer on #4 ran gpt-terra")

    def test_old_unmatched_dispatch_expiry_and_stuck_decisions(self):
        row = SimpleNamespace(exited=False, session=SimpleNamespace(dispatch="one"), harness=None,
                              updated_at=10, repository=REPO, issue=4, role="coder")
        checks = list(worker_checks([row], {"one"}, {"one", "two"}, 2, [], None, False, 1000))
        self.assertEqual([c["name"] for c in checks if c["recovery"]],
                         ["Handoff overdue", "Possible orphaned workers", "Stuck tickets"])
        self.assertIn("1 old dispatch", str(checks))
        self.assertNotIn("two", str(checks))

    def test_checks_fall_into_infrastructure_groups(self):
        self.tracking.accounts.record_check("loop", {"checked_at": time()})
        groups = {row["name"]: row["group"] for row in health(self.tracking, False)["checks"]}
        self.assertEqual({name: groups.get(name) for name in (
            "Roadmap", "Roadmap servers", "Configuration", "Databases", "Fleet loops", "Fleet loop", "Workers",
            "GitHub", "GitHub REST", "GitHub GraphQL", "Accounts")}, {
            "Roadmap": "Service", "Roadmap servers": "Service", "Configuration": "Service", "Databases": "Service",
            "Fleet loops": "Loop", "Fleet loop": "Loop", "Workers": "Loop",
            "GitHub": "GitHub", "GitHub REST": "GitHub", "GitHub GraphQL": "GitHub", "Accounts": "Accounts"})
        self.assertTrue(set(groups.values()) <= set(GROUPS))

    def test_ticket_alerts_leave_the_overall_status(self):
        row = SimpleNamespace(exited=False, session=SimpleNamespace(dispatch="one"), harness=None,
                              updated_at=10, repository=REPO, issue=4, role="coder")
        rows = [*worker_checks([row], set(), set(), 2, [], None, False, 1000),
                *loop_checks({"checked_at": 100, "uncertain_replacements": [{}],
                              "actions": [{"kind": "handoff", "repository": REPO, "issue": 4, "state": "failed"}]}, False, 101)]
        body = report("fleet", False, rows, [])
        self.assertEqual(body["status"], "healthy", body)
        self.assertEqual([a["name"] for a in body["alerts"]], ["Lease expired", "Stuck tickets", "Worker ownership", "Handoff"])
        self.assertEqual({c["group"] for c in body["checks"]}, {"Loop"})
        self.assertEqual({a["group"] for a in body["alerts"]}, {"Tickets"})
        self.assertEqual(report("fleet", False, [check("Roadmap", "Down", "Restart it", critical=True, group="Service")], [])["status"], "critical")

    def test_a_check_without_a_group_counts_as_service(self):
        body = report("fleet", False, [check("Checkout pull", "Blocked", "Check the checkout.")], [])
        self.assertEqual((body["status"], body["checks"][0]["group"], body["alerts"]), ("degraded", "Service", []))

    def test_cli_prints_groups_and_counts_ticket_alerts_apart(self):
        body = report("fleet", False, [check("Roadmap", "Running", group="Service"),
                                       check("GitHub REST", "0 points available", "Wait for the reset.", group="GitHub"),
                                       check("Stuck tickets", "2 unresolved alerts", "Review them.", group="Tickets")], [])
        with patch("fleet.cli.health.api", return_value=body), redirect_stdout(StringIO()) as out:
            self.assertEqual(main(["health"]), 1)
        text = out.getvalue()
        self.assertIn("1 of 2 groups healthy", text)
        self.assertIn("GitHub REST", text)
        self.assertIn("Ticket alerts · 1", text)
        self.assertNotIn("Review them.", text)

    def test_process_listing_excludes_shell_commands_and_other_verbs(self):
        output = "Python /opt/bin/fleet serve a\npython3 /opt/bin/fleet loop a\nfleet loop b\nzsh -c fleet loop\nfleet health"
        with patch("fleet.orca.processes.subprocess.run", return_value=SimpleNamespace(stdout=output)):
            self.assertEqual(counts(), {"serve": 1, "loop": 2})

    def test_a_checkout_blocked_twice_in_a_row_is_degraded_until_it_pulls(self):
        self.tracking.accounts.record_check("loop", {"checked_at": time()})
        blocked = {"checked_at": 9, "repository": REPO, "branch": "main", "state": "skipped: local changes",
                   "changed": 3, "blocked": 2}
        self.tracking.accounts.record_check(f"pull:{REPO}", blocked)
        [row] = [row for row in health(self.tracking, False)["checks"] if row["name"] == "Checkout pull"]
        self.assertEqual((row["group"], row["status"]), ("Service", "degraded"))
        self.assertIn(f"{REPO} main", row["detail"])
        self.assertIn("3 changed files", row["detail"])
        self.assertNotIn("Checkout pull", str(health(self.tracking, True)))
        self.tracking.accounts.record_check(f"pull:{REPO}", blocked | {"checked_at": 10, "state": "fast-forwarded", "blocked": 0})
        self.assertNotIn("Checkout pull", str(health(self.tracking, False)))

    def test_checkout_recovery_fits_every_blocker(self):
        for state in ("skipped: local changes", "skipped: on task/x, not main", "failed: fetch: offline"):
            with self.subTest(state=state):
                record = {"repository": REPO, "branch": "main", "state": state, "changed": 0, "blocked": 2}
                [row] = pull_checks({f"pull:{REPO}": record}, [REPO])
                self.assertNotIn("discard", row["recovery"].lower())
                self.assertIn("base branch", row["recovery"])
                self.assertIn("remote access", row["recovery"])
