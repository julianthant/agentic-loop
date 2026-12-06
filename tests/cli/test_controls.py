import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from time import time
from unittest.mock import patch

from fleet.cli import main
from fleet.loop.run.actions import Seat, claim_text, read_claim
from fleet.orca.adapter import retry_id
from fleet.orca.fake import FakeOrca
from fleet.store import LeaseSession, open_project
from fleet.store.accounts import AccountKey, AccountsStore, UsageReading, UsageWindow
from tests.loop.run.support import FakeTracking, row

REPO = "example-org/example-app"
SOL = "codex/gpt-sol/medium"
OPUS = "claude/opus/medium"
MACHINE = f"""
[tiers]
normal = ["{SOL}", "{OPUS}"]
hard = ["{OPUS}"]

[roles]
planner = "claude/fable/medium"
orchestrator = "claude/opus/medium"
audit_lead = "claude/opus/medium"
audit_workers = ["grok/grok-fast/high", "claude/haiku/high"]

[accounts]
local_host = "mac"
[accounts.acct-codex]
orca_id = "provider-id"
agent = "codex"
hosts = ["mac"]

[loop]
paused = true

[limits]
acct-codex = {{ sessions = 1 }}
"""


class ControlsTest(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = directory / "app"
        self.root.mkdir()
        (self.root / ".gitignore").write_text("roadmap/\n", encoding="utf-8")
        (self.root / "fleet.toml").write_text(
            f'repository = "{REPO}"\nboard = 1\nbase_branch = "main"\ntask_ci_workflow = "ci.yml"\n'
            'release_workflow = "release.yml"\nstaging_branch = "staging"\nproduction_branch = "main"\n'
            '[hosts.mac]\ncheckout = "app"\n', encoding="utf-8")
        self.config = config = directory / "config"
        config.mkdir()
        (config / "config.toml").write_text(MACHINE, encoding="utf-8")
        self.accounts = AccountsStore(config / "accounts.sqlite3")
        self.accounts.record_check("loop_run", {"checked_at": time(), "run": "run_fleet"})
        self.accounts.record_pass(
            {AccountKey("mac", agent, f"acct-{agent}"): UsageReading(time(), ()) for agent in ("codex", "claude")},
            now=time())
        self.database = self.root / "roadmap" / "project.sqlite3"
        self.orca = FakeOrca()
        self.tracking = FakeTracking([row(7), row(8, body="Tier: hard\nKind: backend\nBranch: task/b")])
        self.enterContext(patch.dict("os.environ", {"FLEET_CONFIG_DIR": str(config), "ORCA_AGENT_LAUNCH_TOKEN": ""}))
        self.orcas, self.targets = {"local": self.orca}, []
        self.enterContext(patch("fleet.cli.start.Orca", self.orca_at))
        self.enterContext(patch("fleet.cli.start.TrackingClient", lambda url, token: self.tracking))
        self.reads = []
        self.enterContext(patch("fleet.cli.start.check_accounts", self.read_usage))
        self.enterContext(patch("fleet.cli.handoff.check_accounts", self.read_usage))

    def read_usage(self, store, machine):
        """Stands in for the just-in-time Orca read: records what Orca shows now, if a test set it."""
        self.reads.append(time())
        if getattr(self, "orca_shows", None):
            store.record_pass({key: UsageReading(time(), windows) for key, windows in self.orca_shows.items()}, now=time())

    def orca_at(self, **target):
        self.targets.append(target)
        orca = self.orcas.setdefault(target["environment"], FakeOrca())
        orca.coordinator = target.get("coordinator")
        return orca

    def add_remote_host(self):
        with (self.config / "config.toml").open("a", encoding="utf-8") as config:
            config.write('\n[hosts.pc]\nenvironment = "Paired PC"\n'
                         '[accounts.acct-pc]\nagent = "codex"\nhosts = ["pc"]\n')
        with (self.root / "fleet.toml").open("a", encoding="utf-8") as project:
            project.write('[hosts.pc]\ncheckout = "app"\n')
        keys = [AccountKey("mac", "codex", "acct-codex"), AccountKey("mac", "claude", "acct-claude"),
                AccountKey("pc", "codex", "acct-pc")]
        self.accounts.record_pass({key: UsageReading(time(), ()) for key in keys}, now=time())

    def fleet(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main([*argv, "--project", str(self.root)])
        return code, out.getvalue(), err.getvalue()

    def leases(self):
        with open_project(self.database) as store:
            return store.list_leases()

    def live_workers(self):
        return [worker for worker in self.orca.workers if worker["state"] != "stopped"]

    def starts(self):
        return [fields for name, fields in self.orca.calls if name == "start_worker"]

    def record_terminal(self, terminal):
        self.terminal_at = getattr(self, "terminal_at", time()) + 1
        self.accounts.record_check("loop_run", {
            "checked_at": self.terminal_at, "run": "run_fleet", "terminal": terminal})

    def named_terminals(self):
        return {target["coordinator"] for target in self.targets}

    def test_manual_start_works_while_paused_and_seats_the_first_free_route(self):
        code, out, err = self.fleet("start", "7")
        self.assertEqual((code, err), (0, ""))
        [lease] = self.leases()
        self.assertEqual((lease.issue, lease.role, lease.session.route, lease.session.tier),
                         (7, "coder", SOL, "normal"))
        self.assertEqual(json.loads(out)["route"], SOL)
        claim, *writes = self.tracking.cards
        self.assertEqual(writes, [(7, "stage", "Coding"), (7, "agent", SOL), (7, "status", "In Progress")])
        self.assertEqual(claim[:2], (7, "agent"))
        token, host, route, _ = read_claim(claim[2])
        self.assertEqual((len(token), host, route), (12, lease.session.host, SOL))
        self.assertIn(f"claim-{token}", self.starts()[0]["request"])
        self.assertEqual(self.starts()[0]["title"], "#7 coder · gpt-sol")
        self.assertEqual((self.starts()[0]["run"], self.starts()[0]["account"]), ("run_fleet", "provider-id"))
        self.assertEqual(lease.session.account, "acct-codex")

    def test_manual_release_holds_the_ticket_closes_both_roles_and_posts_the_reason(self):
        self.assertEqual(self.fleet("start", "7")[0], 0)
        with open_project(self.database) as store:
            store.open_lease(7, "reviewer", repository=REPO, stage="Reviewing",
                             session=LeaseSession("review-dispatch", "review-pane", "mac", "acct-claude",
                                                  OPUS, "normal"))
        with patch("fleet.cli.release.GitHub", autospec=True) as github:
            args = ("release", "7", "--reason", "Waiting for operator availability")
            code, out, error = self.fleet(*args)
            self.assertEqual((code, error), (0, ""))
            self.assertEqual(json.loads(out)["released"], ["coder", "reviewer"])
            self.assertEqual(self.fleet(*args)[0], 0)
            github.return_value.comment.assert_called_once_with(REPO, 7,
                                                               "Fleet release: Waiting for operator availability")
        self.assertEqual(self.leases(), [])
        self.assertEqual(self.live_workers(), [])
        self.assertIn(("stop_worker", {"dispatch": "review-dispatch", "terminal": "review-pane"}), self.orca.calls)
        self.assertEqual(self.tracking.rows[0]["card"]["stage"], {"name": "Needs you"})

    def test_a_start_from_an_agent_terminal_reruns_in_a_plain_terminal(self):
        self.orca.terminal_replies = [(0, '{"issue": 7}\n'), (75, "fleet start: waiting: no seat\n")]
        with patch.dict("os.environ", {"ORCA_AGENT_LAUNCH_TOKEN": "token"}), \
                patch("sys.argv", ["bin/fleet", "start", "7", "--route", SOL]):
            self.assertEqual(self.fleet("start", "7", "--route", SOL), (0, '{"issue": 7}\n', ""))
            self.assertEqual(self.fleet("start", "7", "--route", SOL), (75, "", "fleet start: waiting: no seat\n"))
        [(name, fields), _] = self.orca.calls
        self.assertEqual(name, "terminal_output")
        # The plain terminal has neither this directory nor this environment, so both travel as arguments.
        self.assertEqual(fields["argv"][-8:], ["start", "7", "--route", SOL, "--project", str(self.root.resolve()),
                                              "--tracking", "http://127.0.0.1:8790"])
        self.assertEqual((self.database.exists(), self.tracking.cards), (False, []))

    def test_legacy_tier_lines_start_on_fleet_tiers_and_an_unknown_tier_waits(self):
        self.tracking.rows += [row(9, body="Tier: backend, hard\nBranch: task/c"),
                               row(10, body="Tier: operator live run\nBranch: task/d")]
        self.assertEqual(self.fleet("start", "9")[0], 0)
        self.assertEqual(self.leases()[0].session.tier, "hard")
        code, _, error = self.fleet("start", "10", "--route", SOL)
        self.assertEqual(code, 75)
        self.assertIn("waiting: unknown tier 'operator live run'; the tiers are normal, hard, top", error)

    def test_manual_start_refuses_without_a_bound_run_before_claiming(self):
        self.accounts.record_check("loop_run", {"checked_at": time() + 1, "run": None})
        code, _, error = self.fleet("start", "7")
        self.assertEqual(code, 1)
        self.assertIn("no bound Fleet Run", error)
        self.assertEqual((self.tracking.cards, self.orca.workers, self.leases()), ([], [], []))

    def test_a_rerun_after_a_crashed_start_reuses_the_claim_on_the_card(self):
        self.orca.fail_next("ensure_worktree")
        self.assertEqual(self.fleet("start", "7")[0], 1)
        self.assertEqual(self.fleet("start", "7")[0], 0)
        claims = [value for number, field, value in self.tracking.cards if field == "agent" and read_claim(value)]
        self.assertEqual(len(set(claims)), 1)
        self.assertEqual(len([name for name, _ in self.orca.calls if name == "ensure_worktree"]), 2)
        self.assertEqual(len(self.live_workers()), 1)

    def test_start_with_a_route_seats_that_route(self):
        code, _, err = self.fleet("start", "7", "--route", OPUS)
        self.assertEqual((code, err), (0, ""))
        self.assertEqual([lease.session.route for lease in self.leases()], [OPUS])
        self.assertEqual(self.starts()[0]["model"], "opus")

    def test_start_with_a_full_route_waits_and_never_falls_to_another(self):
        self.assertEqual(self.fleet("start", "7")[0], 0)  # acct-codex now holds its one session
        code, out, err = self.fleet("start", "8", "--route", SOL)
        self.assertEqual((code, out), (75, ""))
        self.assertIn("waiting", err)
        self.assertEqual([lease.issue for lease in self.leases()], [7])
        self.assertEqual(len(self.orca.workers), 1)
        self.assertNotIn(8, [card[0] for card in self.tracking.cards])

    def test_a_start_picks_from_a_reading_taken_at_pick_time(self):
        codex, claude = AccountKey("mac", "codex", "acct-codex"), AccountKey("mac", "claude", "acct-claude")
        self.accounts.record_pass({codex: UsageReading(time(), (UsageWindow("session", 10, None),)),
                                   claude: UsageReading(time(), ())}, now=time())  # the cached view: codex is free
        self.orca_shows = {codex: (UsageWindow("session", 100, time() + 600),), claude: ()}
        code, _, err = self.fleet("start", "7")
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self.reads), 1)
        self.assertEqual([lease.session.account for lease in self.leases()], ["acct-claude"])

    def test_start_refuses_a_ticket_that_has_a_coder(self):
        self.fleet("start", "7")
        code, _, err = self.fleet("start", "7")
        self.assertEqual(code, 1)
        self.assertIn("fleet restart", err)
        self.assertEqual(len(self.orca.workers), 1)

    def test_start_refuses_an_unknown_route_and_ticket(self):
        self.assertEqual(self.fleet("start", "9")[0], 1)
        with self.assertRaises(SystemExit):
            self.fleet("start", "7", "--route", "codex/only-two")
        self.assertEqual((self.orca.workers, self.leases()), ([], []))

    def test_start_refuses_a_feature_and_an_untyped_issue(self):
        self.tracking.rows[0]["type"] = {"name": "Feature"}
        self.tracking.rows[1]["type"] = None
        for number, named in (("7", "Feature"), ("8", "no issue type")):
            code, _, err = self.fleet("start", number)
            self.assertEqual(code, 1)
            self.assertIn(named, err)
            self.assertIn("Task or Bug", err)
        self.assertEqual((self.tracking.cards, self.orca.workers, self.leases()), ([], [], []))

    def test_hand_starts_act_as_the_loops_coordinator_terminal(self):
        self.accounts.record_check("loop_run", {"checked_at": time() + 1, "run": "run_fleet", "terminal": "term_loop"})
        self.assertEqual(self.fleet("start", "7")[0], 0)
        self.assertEqual(self.targets[-1], {"environment": "local", "coordinator": "term_loop"})

    def test_start_takes_a_free_seat_on_a_remote_host(self):
        self.add_remote_host()
        self.assertEqual(self.fleet("start", "7")[0], 0)  # acct-codex now holds its one session
        code, out, err = self.fleet("start", "8", "--route", SOL)
        self.assertEqual((code, err), (0, ""))
        self.assertEqual({lease.issue: lease.session.host for lease in self.leases()}, {7: "mac", 8: "pc"})
        self.assertEqual(self.targets[-1]["environment"], "Paired PC")
        [start] = [fields for name, fields in self.orcas["Paired PC"].calls if name == "start_worker"]
        self.assertNotIn("FLEET_DB=", start["brief"])
        self.assertEqual(json.loads(out)["account"], "acct-pc")

    def test_start_with_a_host_seats_only_that_host(self):
        self.add_remote_host()
        self.assertEqual(self.fleet("start", "7", "--host", "pc")[0], 0)
        self.assertEqual([lease.session.host for lease in self.leases()], ["pc"])
        self.assertEqual(self.orca.workers, [])
        code, _, err = self.fleet("start", "8", "--host", "elsewhere")
        self.assertEqual(code, 1)
        self.assertIn("elsewhere", err)

    def test_a_claim_off_the_loop_host_is_refused_until_reserved_and_then_only_replayed(self):
        self.add_remote_host()
        config = self.config / "config.toml"
        config.write_text('goal_first = ["codex"]\n' + config.read_text(encoding="utf-8"), encoding="utf-8")
        self.tracking.rows[0]["card"]["agent"] = {"text": claim_text(Seat("pc", "acct-pc", SOL, "normal", "0123456789ab"))}
        reserved = {"run": "run_fleet", "host": "pc", "account": "acct-pc", "route": SOL, "tier": "normal",
                    "orca_account": "acct-pc", "checked_at": time()}
        for argv, refusal in ((("start", "7"), "off the loop host"), (("start", "7", "--host", "mac"), "off the loop host"),
                              (("start", "7", "--host", "mac"), "replay it"), (("start", "7", "--route", OPUS), "replay it")):
            if refusal == "replay it":  # Orca may have started the reserved worker; a new claim would start a second
                self.accounts.record_check(f"worker_start:{retry_id(f'fleet:{REPO}#7:coder:claim-0123456789ab')}", reserved)
            code, _, err = self.fleet(*argv)
            self.assertEqual((code, refusal in err), (1, True))
        self.assertEqual((self.starts(), self.orcas.get("Paired PC") and self.orcas["Paired PC"].workers), ([], None))
        self.assertEqual(self.fleet("start", "7")[0], 0)
        self.assertEqual((len(self.orcas["Paired PC"].workers), [lease.session.host for lease in self.leases()]), (1, ["pc"]))

    def test_restart_leaves_exactly_one_live_coder(self):
        self.fleet("start", "7")
        code, out, err = self.fleet("restart", "7")
        self.assertEqual((code, err), (0, ""))
        [lease] = self.leases()
        [worker] = self.live_workers()
        self.assertEqual((lease.session.dispatch, lease.restarts), (worker["dispatchId"], 1))
        self.assertEqual(json.loads(out)["dispatch"], worker["dispatchId"])
        self.assertIn("A session before you stopped", self.starts()[-1]["brief"])
        self.assertEqual(self.tracking.cards[-1], (7, "agent", SOL))

    def test_restart_refuses_a_ticket_with_no_coder(self):
        code, _, err = self.fleet("restart", "7")
        self.assertEqual((code, self.orca.workers), (1, []))
        self.assertIn("fleet start", err)

    def test_reroute_by_tier_records_the_tier_and_restarts_on_it(self):
        self.fleet("start", "7")
        code, _, err = self.fleet("reroute", "7", "--tier", "hard")
        self.assertEqual((code, err), (0, ""))
        [lease] = self.leases()
        self.assertEqual((lease.session.tier, lease.session.route, lease.restarts), ("hard", OPUS, 1))
        self.assertEqual(len(self.live_workers()), 1)
        self.assertEqual(self.tracking.cards[-1], (7, "agent", OPUS))

    def test_reroute_by_route_records_the_route_before_the_restart(self):
        self.fleet("start", "7")
        self.tracking.cards.clear()
        code, _, err = self.fleet("reroute", "7", "--route", OPUS)
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(self.tracking.cards[0], (7, "agent", OPUS))
        [lease] = self.leases()
        self.assertEqual((lease.session.route, lease.session.tier), (OPUS, "normal"))
        self.assertEqual([worker["model"] for worker in self.live_workers()], ["opus"])

    def test_reroute_refuses_an_unknown_tier(self):
        self.fleet("start", "7")
        self.assertEqual(self.fleet("reroute", "7", "--tier", "huge")[0], 1)
        self.assertEqual(self.leases()[0].restarts, 0)

    def test_plan_start_starts_a_planner_on_the_planner_model(self):
        code, _, err = self.fleet("plan", "start", "--issue", "12")
        self.assertEqual((code, err), (0, ""))
        [start] = self.starts()
        self.assertEqual((start["agent"], start["model"], start["title"]), ("claude", "fable", "#12 planner · fable"))
        self.assertEqual(start["worktree"], str(self.root.resolve()))
        self.assertIn(f"{REPO}#12", start["brief"])
        self.assertEqual(self.leases(), [])
        self.fleet("plan", "start", "--issue", "12")
        self.assertEqual(len(self.orca.workers), 1)  # a repeat finds the same planner

    def test_audit_start_names_the_audit_workers_from_machine_config(self):
        code, _, err = self.fleet("audit", "start")
        self.assertEqual((code, err), (0, ""))
        [start] = self.starts()
        self.assertEqual((start["model"], start["title"]), ("opus", "audit lead · opus"))
        for route in ("grok/grok-fast/high", "claude/haiku/high"):
            self.assertIn(route, start["brief"])

    def test_ticket_check_start_runs_on_the_orchestrator_model(self):
        code, _, err = self.fleet("ticket-check", "start")
        self.assertEqual((code, err), (0, ""))
        [start] = self.starts()
        self.assertEqual((start["model"], start["title"]), ("opus", "ticket check · opus"))
        self.assertIn("overlap", start["brief"])
        self.assertIn("out of date", start["brief"])

    def test_restart_and_reroute_name_the_loop_terminal_current_at_the_call(self):
        self.record_terminal("term_first")
        self.assertEqual(self.fleet("start", "7")[0], 0)
        self.record_terminal("term_second")
        self.targets.clear()
        self.assertEqual(self.fleet("restart", "7")[0], 0)
        self.assertEqual(self.named_terminals(), {"term_second"})
        self.record_terminal("term_third")
        self.targets.clear()
        self.assertEqual(self.fleet("reroute", "7", "--tier", "hard")[0], 0)
        self.assertEqual(self.named_terminals(), {"term_third"})

    def test_a_refused_start_retries_with_a_new_request_and_the_current_terminal(self):
        self.record_terminal("term_first")
        self.assertEqual(self.fleet("start", "7")[0], 0)
        started = {fields["request"] for fields in self.starts()}
        self.orca.fail_next("start_worker", code="consumer_fenced")
        self.record_terminal("term_second")
        self.targets.clear()
        code, _, err = self.fleet("restart", "7")
        self.assertEqual(code, 1)
        self.assertIn("start_worker failed", err)
        self.assertEqual(self.leases()[0].restarts, 0)
        self.assertEqual(len(self.live_workers()), 1)
        refused = self.starts()[-1]["request"]
        self.assertNotIn(refused, started)
        self.assertEqual(self.named_terminals(), {"term_second"})
        self.record_terminal("term_third")
        self.targets.clear()
        code, _, err = self.fleet("reroute", "7", "--tier", "hard")
        self.assertEqual((code, err), (0, ""))
        self.assertNotEqual(self.starts()[-1]["request"], refused)
        self.assertEqual(self.named_terminals(), {"term_third"})
        self.assertEqual(len(self.live_workers()), 1)

    def test_an_unknown_start_outcome_joins_on_the_same_request(self):
        self.record_terminal("term_first")
        self.assertEqual(self.fleet("start", "7")[0], 0)
        self.orca.fail_next("start_worker", request="orca-join-1")
        self.assertEqual(self.fleet("restart", "7")[0], 1)
        unknown = self.starts()[-1]["request"]
        self.record_terminal("term_second")
        self.targets.clear()
        self.assertEqual(self.fleet("restart", "7")[0], 0)
        self.assertEqual(self.starts()[-1]["request"], unknown)
        self.assertEqual(self.named_terminals(), {"term_second"})
