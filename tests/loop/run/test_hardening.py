import json
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from fleet.loop.run.actions import Seat, claim_text
from fleet.loop.run.inputs import read_ticket, unknown_tier
from fleet.orca.adapter import run_command
from fleet.orca.worker_environment import write_environment
from fleet.store import open_project
from fleet.store.accounts import AccountKey, AccountsStore, UsageReading, UsageWindow

from .support import MACHINE, ROUTE, LoopCase, row
from .test_run import CrashAfterStart, HangingOrca


def workers(orca):
    return len(orca.workers)


class CardTest(LoopCase):
    def test_a_live_lease_whose_card_stayed_in_todo_gets_its_card_written(self):
        self.open_lease(age=60)
        self.check()
        self.assertIn((1, "agent", ROUTE), self.tracking.cards)
        self.assertIn((1, "status", "In Progress"), self.tracking.cards)
        self.assertEqual(self.orcas["mac"].workers, [])


class KeyTest(LoopCase):
    def test_a_ticket_back_in_todo_starts_a_new_worker(self):
        self.check()
        with open_project(self.project.database) as store:
            store.delete_lease(1, "coder")
        self.tracking.rows[0]["card"] = {"status": {"name": "Todo"}}
        self.check()
        self.assertEqual(workers(self.orcas["mac"]), 2)

    def test_a_new_lease_life_restarts_under_a_new_key(self):
        self.open_lease(age=16 * 60)
        self.check()
        with open_project(self.project.database) as store:
            store.delete_lease(1, "coder")
        self.clock.now += 5
        self.open_lease(age=16 * 60)
        self.check()
        self.assertEqual(workers(self.orcas["mac"]), 2)


class SeatTest(LoopCase):
    def two_accounts(self, busy=None):
        self.accounts.record_pass({
            AccountKey("mac", "codex", name): UsageReading(
                time.time(), (UsageWindow("5h", 50, None),) if name == busy else ())
            for name in ("acct-mac", "acct-mac-2")}, now=time.time())

    def test_a_rerun_records_the_seat_the_replayed_worker_runs_on(self):
        self.two_accounts()
        self.loop.orcas["mac"] = CrashAfterStart()
        self.check()
        self.two_accounts(busy="acct-mac")
        self.clock.now += 61
        self.check()
        self.assertEqual([lease.session.account for lease in self.leases()], ["acct-mac"])

    def test_a_claim_for_a_zero_session_account_never_launches(self):
        for cap in (0, {"gpt": 0}):
            with self.subTest(cap=cap):
                self.loop.machine = MACHINE | {"limits": {"acct-mac": {"sessions": cap}}}
                claim = claim_text(Seat("mac", "acct-mac", ROUTE, "normal", "existing"))
                self.tracking.rows[0]["card"]["agent"] = {"text": claim}
                [action] = self.check()["actions"]
                self.assertIn("allows no sessions", action["state"])
                self.assertEqual(self.orcas["mac"].workers, [])

    def test_a_seat_taken_by_a_start_in_flight_is_counted(self):
        self.loop.machine = MACHINE | {"limits": {"acct-mac": {"sessions": 1}}}
        orca = self.loop.orcas["mac"] = HangingOrca()
        self.addCleanup(orca.release.set)
        self.loop.check()
        self.tracking.rows.append(row(2, body="Branch: task/b"))
        states = {action["issue"]: action["state"] for action in self.loop.check()["actions"]}
        self.assertTrue(states[2].startswith("waiting: "), states)


class TierTest(unittest.TestCase):
    def test_a_tier_line_that_is_not_a_configured_tier_stays_unknown(self):
        tiers = {"normal": [], "hard": [], "top": []}
        forms = {"hard": "hard", "normal": "normal", "`Normal`": "normal", "top": "top",
                 "backend, hard": "backend, hard", "backend, not multi-step": "backend, not multi-step",
                 "backend": "backend", "easy": "easy", "UI, simple": "ui, simple", "docs": "docs",
                 "operator live run": "operator live run"}
        for line, expected in forms.items():
            with self.subTest(line):
                ticket, _ = read_ticket(row(body=f"Tier: {line}"), tiers)
                self.assertEqual(ticket.tier, expected)
                if expected not in tiers:
                    self.assertIn(f"unknown tier {expected!r}", unknown_tier(ticket.tier, tiers))
        self.assertEqual(read_ticket(row(body="Branch: task/a"), tiers)[0].tier, "normal")

    def test_an_indented_or_lowercase_tier_line_is_read_and_held_when_unknown(self):
        tiers = {"normal": [], "hard": []}
        for body in ("Branch: task/a\n  Tier: easy", "Branch: task/a\ntier: easy", "Branch: task/a\n\tTIER: Easy",
                     "Branch: task/a\n\u00a0Tier: easy", "Branch: task/a\n\u2003\u00a0tier: easy"):
            with self.subTest(body):
                ticket, _ = read_ticket(row(body=body), tiers)
                self.assertEqual(ticket.tier, "easy")
                self.assertIn("unknown tier 'easy'", unknown_tier(ticket.tier, tiers))
        self.assertEqual(read_ticket(row(body="  kind: UI\nTier: normal"), tiers)[1].kind, "ui")
        self.assertEqual(read_ticket(row(body="\u00a0Kind: UI\nTier: normal"), tiers)[1].kind, "ui")
        self.assertEqual(read_ticket(row(body="T\u0131er: easy\nK\u0131nd: ui"), tiers)[0].tier, "normal")

    def test_a_mixed_case_tier_key_is_matched_exactly_before_the_casefold_fallback(self):
        for tiers, forms in (({"Fast": []}, {"Fast": "Fast", "fast": "fast", "FAST": "fast"}),
                             ({"Fast": [], "fast": []}, {"Fast": "Fast", "fast": "fast", "FAST": "fast"}),
                             ({"normal": []}, {"Normal": "normal", "normal": "normal"})):
            for line, expected in forms.items():
                with self.subTest(tiers=tiers, line=line):
                    ticket, _ = read_ticket(row(body=f"Tier: {line}"), tiers)
                    self.assertEqual(ticket.tier, expected)
        self.assertIsNone(unknown_tier(read_ticket(row(body="Tier: Fast"), {"Fast": []})[0].tier, {"Fast": []}))
        self.assertIn("unknown tier 'fast'", unknown_tier(read_ticket(row(body="Tier: fast"), {"Fast": []})[0].tier,
                                                            {"Fast": []}))

    def test_the_kind_line_names_the_kind_and_a_ui_or_docs_tier_line_infers_it(self):
        tiers = {"normal": [], "ui": []}
        kinds = {"Tier: normal\nKind: UI": "ui", "Tier: normal": "backend", "Tier: UI, simple": "ui",
                 "Tier: docs": "docs", "Tier: UI": "ui", "Tier: backend": "backend",
                 "Tier: UI, simple\nKind: backend": "backend", "Tier: ui\nKind: backend": "backend"}
        for body, kind in kinds.items():
            with self.subTest(body):
                self.assertEqual(read_ticket(row(body=body), tiers)[1].kind, kind)
        ticket, info = read_ticket(row(body="Tier: ui"), tiers)
        self.assertEqual((ticket.tier, info.kind, unknown_tier(ticket.tier, tiers)), ("ui", "ui", None))


class RemoteTest(LoopCase):
    hosts = ("mac", "pc")

    def test_a_remote_seat_starts_on_its_host_with_an_api_heartbeat(self):
        self.loop.machine = MACHINE | {"limits": {"acct-mac": {"sessions": 0}}}
        [start] = self.check()["actions"]
        self.assertEqual(start["state"], "starting")
        self.assertEqual(self.orcas["mac"].workers, [])
        [lease] = self.leases()
        self.assertEqual(lease.session.host, "pc")
        [fields] = [fields for name, fields in self.orcas["pc"].calls if name == "start_worker"]
        self.assertEqual(fields["worktree"], "/checkouts/pc-worktrees/task/a")
        [binding] = [fields for name, fields in self.orcas["pc"].calls if name == "bind_worker_environment"]
        self.assertEqual(binding["terminal"], lease.session.terminal)
        self.assertEqual(binding["values"]["FLEET_API_URL"], "https://tracking.example")
        self.assertEqual(binding["values"]["FLEET_DB"], "")
        self.assertNotIn("FLEET_DB=", fields["brief"])
        self.assertNotIn(str(self.dir), fields["brief"])

    def test_remote_bound_hook_posts_with_the_worker_hosts_api_settings(self):
        requests = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                requests.append((self.path, self.headers.get("Authorization"), payload))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"owned":true}' if payload["action"] == "environment" else b"{}")

        server = self.enterContext(HTTPServer(("127.0.0.1", 0), Handler))
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)

        self.loop.machine = MACHINE | {"limits": {"acct-mac": {"sessions": 0}}}
        self.tracking.url = "file://coordinator.invalid"
        self.check()
        [lease] = self.leases()
        [binding] = [fields for name, fields in self.orcas["pc"].calls if name == "bind_worker_environment"]
        host_dir = self.dir / "worker-config"
        host_dir.mkdir()
        write_environment(AccountsStore(host_dir / "accounts.sqlite3"), binding["terminal"], binding["values"])
        fleet = Path(__file__).resolve().parents[3] / "bin" / "fleet"
        code, output = run_command([
            "env", f"FLEET_CONFIG_DIR={host_dir}", f"FLEET_DB={self.dir / 'wrong.sqlite3'}",
            f"FLEET_API_URL=http://127.0.0.1:{server.server_port}", "FLEET_API_TOKEN=test-token",
            f"ORCA_TERMINAL_HANDLE={lease.session.terminal}", "/bin/sh", "-c",
            """printf %s '{"hook_event_name":"UserPromptSubmit"}' | "$1" lease hook""", "shell", str(fleet),
        ], timeout=5)
        self.assertEqual(code, 0, output)
        self.assertEqual(requests, [
            ("/api/leases?repo=example-org%2Fexample-app&number=1", "Bearer test-token",
             {"action": "environment", "role": "coder", "dispatch": lease.session.dispatch,
              "terminal": lease.session.terminal}),
            ("/api/leases?repo=example-org%2Fexample-app&number=1", "Bearer test-token",
             {"action": "update", "role": "coder", "dispatch": lease.session.dispatch,
              "terminal": lease.session.terminal, "event": {"kind": "prompt"}}),
        ])
        self.assertFalse((self.dir / "wrong.sqlite3").exists())

    def test_a_dead_remote_coder_restarts_on_the_same_host(self):
        self.open_lease(host="pc", age=16 * 60)
        self.orcas["pc"].terminal_replies.append((0, ""))
        self.check()
        [restart] = [action for action in self.check()["actions"] if action["kind"] == "restart"]
        self.assertEqual(restart["state"], "started; coders codex 0")
        self.assertEqual(self.orcas["mac"].workers, [])
        [lease] = self.leases()
        self.assertEqual((lease.session.host, lease.restarts), ("pc", 1))

    def test_an_unreachable_claimed_host_waits_even_when_a_local_seat_is_free(self):
        claim = claim_text(Seat("pc", "acct-pc", ROUTE, "normal", "existing"))
        self.tracking.rows[0]["card"]["agent"] = {"text": claim}
        self.orcas["pc"].down = True
        self.check()
        result = self.check()
        self.assertEqual(result["hosts_down"], ["pc"])
        self.assertIn("host down", result["actions"][0]["state"])
        self.assertEqual(self.tracking.rows[0]["card"]["agent"]["text"], claim)
        self.assertEqual((self.orcas["mac"].workers, self.orcas["pc"].workers, self.leases()), ([], [], []))

    def test_a_dead_remote_coder_waits_if_its_host_is_down(self):
        self.open_lease(host="pc", age=16 * 60)
        self.orcas["pc"].down = True
        self.check()
        [restart] = [action for action in self.check()["actions"] if action["kind"] == "restart"]
        self.assertIn("host down", restart["state"])
        self.assertEqual((self.orcas["mac"].workers, self.orcas["pc"].workers), ([], []))


if __name__ == "__main__":
    unittest.main()
