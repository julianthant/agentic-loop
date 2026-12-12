import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
from types import SimpleNamespace
from unittest.mock import patch

from fleet.config.machine import load_machine
from fleet.loop.decide import Action
from fleet.loop.run.actions import Seat, claim_text, launch_worker, request_key
from fleet.loop.run.briefs import launch_prompt
from fleet.loop.run.seating import seatable
from fleet.orca import Orca
from fleet.orca.adapter import OrcaError, retry_id
from fleet.orca.fake import FakeOrca
from fleet.orca.launch import launch_operation
from fleet.store import LeaseSession, open_project
from fleet.store.accounts import AccountKey, AccountsStore, UsageReading
from fleet.tracking.api import Project as TrackedProject, Tracking
from tests.orca.support import PairedRunner, Runner
from tests.orca.test_worker_start import fail

from .support import MACHINE, REPO, ROUTE, LoopCase


class ProvenCloses(FakeOrca):
    def start_worker(self, **fields):
        return super().start_worker(**fields) | {"pane": "pane-1", "execution_host": "host-a"}

    def call(self, *args, **_):
        self.record("call", argv=args)
        return {}


class UnknownLaunchOnce(FakeOrca):
    lost = False

    def start_worker(self, **fields):
        if not self.lost:
            self.lost = True
            self.record("start_worker", **{k: v for k, v in fields.items() if k != "before_start"})
            fields["before_start"]()
            raise OrcaError("agent launch: timed out")
        return super().start_worker(**fields)


class LostCloseOnce(FakeOrca):
    lost = False

    def start_worker(self, **fields):
        if not self.lost:
            self.lost = True
            self.record("start_worker", **{k: v for k, v in fields.items() if k not in ("before_start", "note_host")})
            fields["before_start"]()
            fields["note_host"]("local")
            raise OrcaError("agent launch opened t1 but its prompt was unconfirmed; Orca has not confirmed it")
        return super().start_worker(**fields)


class RacingReservation(FakeOrca):
    def __init__(self, accounts, key, winner):
        super().__init__()
        self.accounts, self.key, self.winner = accounts, key, winner

    def start_worker(self, **fields):
        self.accounts.record_check(self.key, self.winner | {"checked_at": time()})
        return super().start_worker(**fields)


class GoalFirstTest(LoopCase):
    def setUp(self):
        super().setUp()
        self.loop.machine = {**MACHINE, "goal_first": ["codex"]}

    def starts(self):
        return [fields for name, fields in self.orcas["mac"].calls if name == "start_worker"]

    def test_a_goal_first_agent_binds_its_lease_identity_to_the_launched_terminal(self):
        self.check()
        [start] = self.starts()
        [lease] = self.leases()
        self.assertTrue(start["goal_first"])
        self.assertTrue(lease.session.dispatch.startswith("launch-"))
        self.assertTrue(start["brief"].startswith("Implement "))
        bound = self.accounts.read_worker_environment(lease.session.terminal)["values"]
        self.assertEqual((bound["FLEET_DISPATCH_ID"], bound["FLEET_RUN"]), (lease.session.dispatch, "run_fleet"))
        self.assertNotIn("<your Dispatch ID>", start["brief"])
        with open_project(self.project.database) as store:
            store.update_lease(1, "coder", dispatch=lease.session.dispatch, terminal=lease.session.terminal)

    def test_the_launch_operation_is_saved_before_the_start_and_reused_after_an_unknown_outcome(self):
        self.orcas["mac"] = self.loop.orcas["mac"] = UnknownLaunchOnce()
        self.check()
        self.assertEqual(self.leases(), [])
        self.clock.now += 61
        self.check()
        first, second = self.starts()
        self.assertRegex(first["operation"], r"^\d{13}-[0-9a-f]{32}$")
        self.assertEqual((second["operation"], second["request"]), (first["operation"], first["request"]))
        self.assertEqual(len(self.leases()), 1)

    def test_a_goal_first_account_mismatch_stops_the_worker_before_starting_a_new_operation(self):
        orca = self.orcas["mac"] = self.loop.orcas["mac"] = ProvenCloses()
        orca.ran_on = ["other-account"]
        self.check()
        first, second = self.starts()
        stopped, running = orca.workers
        self.assertEqual(stopped["state"], "stopped")
        self.assertNotEqual(first["operation"], second["operation"])
        self.assertTrue(second["reselect"])
        self.assertTrue(second["brief"].startswith("Implement "))
        bound = self.accounts.read_worker_environment(running["terminal"])["values"]
        self.assertEqual(bound["FLEET_DISPATCH_ID"], running["dispatchId"])
        self.assertIsNone(self.accounts.read_worker_environment(stopped["terminal"]))
        self.assertEqual(self.leases()[0].session.dispatch, running["dispatchId"])

    def test_a_retry_replays_the_saved_launch_whatever_the_config_and_title_now_say(self):
        self.orcas["mac"] = self.loop.orcas["mac"] = UnknownLaunchOnce()
        self.check()
        self.loop.machine = MACHINE
        self.tracking.rows[0]["title"] = "renamed"
        self.clock.now += 61
        self.check()
        first, second = self.starts()
        self.assertTrue(second["goal_first"])
        self.assertEqual((second["brief"], second["operation"]), (first["brief"], first["operation"]))

    def test_the_launch_host_found_before_a_close_is_saved_and_given_to_the_replay(self):
        self.orcas["mac"] = self.loop.orcas["mac"] = LostCloseOnce()
        self.check()
        self.clock.now += 61
        self.check()
        first, second = self.starts()
        self.assertEqual((first["launch_host"], second["launch_host"]), (None, "local"))
        self.assertEqual((second["operation"], second["request"]), (first["operation"], first["request"]))
        self.assertEqual(len(self.leases()), 1)

    def test_a_caller_that_lost_the_reservation_to_the_other_way_of_starting_starts_nothing(self):
        request = f"fleet:{REPO}#1:coder:claim-tok"
        winner = {"run": "run_fleet", "host": "mac", "account": "acct-mac", "route": ROUTE, "tier": "normal",
                  "orca_account": "acct-mac", "operation": launch_operation(request, 1765000000000), "brief": "x"}
        orca = RacingReservation(self.accounts, f"worker_start:{retry_id(request)}", winner)
        with self.assertRaisesRegex(OrcaError, "way of starting"):
            launch_worker(orca, self.accounts, MACHINE, Seat("mac", "acct-mac", ROUTE, "normal"), run="run_fleet",
                          worktree="/w", brief="x", title="t", request=request)
        self.assertEqual(orca.workers, [])

    def test_goal_first_agents_take_seats_only_on_the_loop_host(self):
        machine = {**MACHINE, "goal_first": ["grok"]}
        accounts = [SimpleNamespace(key=AccountKey(host, agent, "a")) for host in ("mac", "pc") for agent in ("grok", "codex")]
        self.assertEqual([(a.key.host, a.key.agent) for a in seatable(accounts, machine)],
                         [("mac", "grok"), ("mac", "codex"), ("pc", "codex")])

    def test_a_dead_launched_coder_restarts_launched_and_its_terminal_is_closed(self):
        session = LeaseSession("launch-old", "term_old", "mac", "acct-mac", ROUTE, "normal")
        with open_project(self.project.database, clock=lambda: self.clock.now - 16 * 60) as store:
            store.open_lease(1, "coder", repository=REPO, stage="Coding", session=session)
        self.check()
        self.assertIn(("stop_worker", {"dispatch": "launch-old", "terminal": "term_old"}), self.orcas["mac"].calls)
        [start] = self.starts()
        self.assertTrue(start["goal_first"] and start["brief"].startswith("Implement "))
        [lease] = self.leases()
        self.assertEqual(lease.restarts, 1)
        bound = self.accounts.read_worker_environment(lease.session.terminal)["values"]
        self.assertEqual(bound["FLEET_DISPATCH_ID"], lease.session.dispatch)

    def test_other_agents_keep_the_supervised_worker_start(self):
        self.loop.machine = MACHINE
        self.check()
        [start] = self.starts()
        self.assertFalse(start["goal_first"])
        self.assertEqual(self.leases()[0].session.dispatch, "ctx_1")


class PairedClaimTest(LoopCase):
    hosts = ("mac", "pc")

    def setUp(self):
        super().setUp()
        self.loop.machine = {**MACHINE, "goal_first": ["codex"]}

    def test_a_claim_on_a_paired_host_with_no_reserved_start_needs_a_decision(self):
        claim = claim_text(Seat("pc", "acct-pc", ROUTE, "normal", "0123456789ab"))
        self.tracking.rows[0]["card"]["agent"] = {"text": claim}
        [record] = self.check()["actions"]
        self.assertIn("needs a decision", record["state"])
        self.assertEqual([name for orca in self.orcas.values() for name, _ in orca.calls if name == "start_worker"], [])
        self.assertEqual(self.leases(), [])

    def test_a_claim_on_a_paired_host_whose_start_reserved_its_request_is_replayed_as_reserved(self):
        old = Seat("pc", "acct-pc", ROUTE, "normal", "0123456789ab")
        self.tracking.rows[0]["card"]["agent"] = {"text": claim_text(old)}
        request = request_key(self.project, Action("start", 1, "coder", 0, "normal"), claim=old.claim)
        self.accounts.record_check(f"worker_start:{retry_id(request)}", {
            "run": "run_fleet", "host": "pc", "account": "acct-pc", "route": ROUTE, "tier": "normal",
            "orca_account": "acct-pc", "checked_at": time()})
        self.check()
        [start] = [fields for name, fields in self.orcas["pc"].calls if name == "start_worker"]
        self.assertEqual((start["request"], start["goal_first"]), (request, False))


def _ok(result):
    return 0, json.dumps({"ok": True, "result": result})


class CommandRunner:
    def __init__(self):
        self.calls = []

    def __call__(self, argv, timeout, **_options):
        self.calls.append(argv)
        command = tuple(argv[1:3])
        if command == ("account", "list"):
            return _ok({"codex": {"activeAccountId": "acct"}})
        if command == ("agent", "launch"):
            return _ok({"outcome": {"kind": "terminal", "handle": "t1", "paneKey": "p1"},
                        "prompt": {"outcome": "handed-to-terminal"}})
        if command == ("orchestration", "worker-start"):
            return _ok({"dispatchId": "ctx_1", "effects": [{"kind": "terminal", "role": "agent", "id": "t1"}]})
        if command == ("terminal", "rename"):
            return _ok({})
        raise AssertionError(argv)


class LoadedRouteLaunchTest(unittest.TestCase):
    brief = "Ship the change."

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.accounts = AccountsStore(self.root / "accounts.sqlite3")
        Tracking({REPO: TrackedProject(self.root / "project.sqlite3")}, None,
                 accounts_database=self.accounts.path).register_projects()
        self.accounts.record_pass({AccountKey(host, "codex", "acct"): UsageReading(time(), ())
                                   for host in ("mac", "pc")}, now=time())
        self.enterContext(patch.object(Path, "home", return_value=self.root / "home"))

    def machine(self, extra=""):
        folder = self.root / "config"
        folder.mkdir(exist_ok=True)
        (folder / "config.toml").write_text(
            extra + '[accounts]\nlocal_host = "mac"\n[tiers]\nnormal = ["codex/gpt-sol/medium"]\n',
            encoding="utf-8")
        return load_machine({"FLEET_CONFIG_DIR": str(folder)})

    def launch(self, machine, host):
        runner = CommandRunner()
        session = launch_worker(
            Orca(runner), self.accounts, machine, Seat(host, "acct", "codex/gpt-sol/medium", "normal"),
            run="run_fleet", worktree="/w", brief=self.brief, title="coder", request=f"fleet:{host}")
        return runner, session

    def test_a_loaded_config_with_no_orca_route_launches_through_agent_launch(self):
        runner, session = self.launch(self.machine(), "mac")
        launch = next(argv for argv in runner.calls if tuple(argv[1:3]) == ("agent", "launch"))
        self.assertEqual(launch[launch.index("--prompt") + 1].splitlines()[0], "Ship the change.")
        self.assertNotIn(("orchestration", "worker-start"), [tuple(argv[1:3]) for argv in runner.calls])
        self.assertTrue(session.dispatch.startswith("launch-"))

    def test_only_a_grok_launch_prompt_opens_with_goal(self):
        self.assertEqual(launch_prompt("grok", self.brief).splitlines()[0], "/goal Ship the change.")
        for agent in ("claude", "codex", "antigravity", "cursor"):
            self.assertEqual(launch_prompt(agent, self.brief).splitlines()[0], "Ship the change.")

    def test_a_loaded_goal_first_agent_is_not_seated_off_the_loop_host(self):
        runner = CommandRunner()
        with self.assertRaisesRegex(OrcaError, "only on the loop host"):
            launch_worker(
                Orca(runner), self.accounts, self.machine(), Seat("pc", "acct", "codex/gpt-sol/medium", "normal"),
                run="run_fleet", worktree="/w", brief=self.brief, title="coder", request="fleet:pc-refused")
        self.assertEqual(runner.calls, [])

    def test_an_orca_route_agent_uses_worker_start_off_the_loop_host(self):
        runner, session = self.launch(self.machine('orca_route = ["codex"]\n'), "pc")
        self.assertIn(("orchestration", "worker-start"), [tuple(argv[1:3]) for argv in runner.calls])
        self.assertNotIn(("agent", "launch"), [tuple(argv[1:3]) for argv in runner.calls])
        self.assertEqual(session.dispatch, "ctx_1")

    def test_stale_rename_retires_the_replayed_orca_request_once(self):
        account = _ok({"codex": {"activeAccountId": "acct"}})

        def receipt(name):
            return _ok({"dispatchId": name, "accountId": "acct",
                        "effects": [{"kind": "terminal", "role": "agent", "id": name}]})

        runner = Runner(account, receipt("old"), _ok({}),
                        account, receipt("old"), fail("terminal_handle_stale"),
                        account, _ok({}), account, receipt("new"), _ok({}), _ok({"terminal": {"connected": True}}))
        machine = self.machine('orca_route = ["codex"]\n')

        def start():
            return launch_worker(Orca(runner), self.accounts, machine, Seat("mac", "acct", ROUTE, "normal"),
                                 run="run_fleet", worktree="/w", brief=self.brief, title="coder", request="same")

        self.assertEqual(start().terminal, "old")
        self.assertEqual(start().terminal, "new")
        first, replay, fresh = [argv[argv.index("--retry-request") + 1] for argv in runner.calls
                                if argv[2] == "worker-start"]
        self.assertEqual(first, replay)
        self.assertNotEqual(first, fresh)

    def test_disconnected_launch_with_a_surviving_pane_keeps_its_request(self):
        self.replay_launch(rows=[{"recordedPaneKey": "pane", "handle": "moved"}])

    def test_stale_launch_without_a_receipt_keeps_the_request(self):
        self.replay_launch(stale="launch")

    def test_missing_pane_keeps_the_request_on_stale_rename(self):
        self.replay_launch(pane=None, stale="rename", rows=[{"handle": "worker-0"}])

    def test_missing_pane_keeps_the_request_on_stale_show(self):
        self.replay_launch(pane=None, stale="show", rows=[{"handle": "moved"}])

    def test_uncovered_host_keeps_the_disconnected_launch(self):
        self.replay_launch(hosts=["other"])

    def test_confirmed_absence_replaces_the_disconnected_launch_once(self):
        for pane, host in (("pane", "local"), (None, "local"), ("pane", None), (None, None)):
            with self.subTest(pane=pane, host=host):
                self.replay_launch(pane=pane, host=host, replace=True)

    def replay_launch(self, *, rows=(), hosts=("local",), pane="pane", host="local", stale=None, replace=False):
        machine, workers, operations = self.machine(), {}, []
        def runner(argv, timeout):
            command = tuple(argv[1:3])
            if command == ("agent", "launch"):
                operation = argv[argv.index("--retry-launch") + 1]
                operations.append(operation)
                if len(operations) == 2 and stale == "launch":
                    return fail("terminal_handle_stale")
                handle = workers.setdefault(operation, f"worker-{len(workers)}")
                return _ok({"outcome": {"kind": "terminal", "handle": handle, "paneKey": pane,
                                        "executionHostId": host},
                            "accountId": "acct", "prompt": {"outcome": "handed-to-terminal"}})
            if command == ("account", "list"):
                return _ok({"codex": {"activeAccountId": "acct"}})
            if command == ("account", "select"):
                return _ok({})
            if command == ("terminal", "list"):
                self.assertEqual(argv[argv.index("--worktree") + 1], "path:/w")
                return _ok({"hostScope": {"hostIds": hosts}, "terminals": rows})
            if command in (("terminal", "show"), ("terminal", "rename")):
                if len(operations) == 2 and stale == argv[2]:
                    return fail("terminal_handle_stale")
                return _ok({"terminal": {"connected": len(operations) != 2}})
            raise AssertionError(argv)
        def start():
            return launch_worker(Orca(runner), self.accounts, machine, Seat("mac", "acct", ROUTE, "normal"),
                                 worktree=None, workspace=SimpleNamespace(created=None, resolve=lambda: "/w"),
                                 run="run_fleet", brief=self.brief, title="coder", request=f"same-{pane}-{host}")
        first = start()
        if replace:
            second = start()
            self.assertNotEqual(first.terminal, second.terminal)
            self.assertEqual(start(), second)
            self.assertEqual(len(workers), 2)
            self.assertEqual(operations[2], operations[3])
        else:
            with self.assertRaises(OrcaError):
                start()
            self.assertEqual(start(), first)
            self.assertEqual(len(workers), 1)
        self.assertEqual(operations[0], operations[1])

    def test_stale_transport_close_during_restore_replays_the_live_worker(self):
        paired = PairedRunner()
        requests, workers, failed = [], {}, []
        selected = "previous"

        def command(argv, timeout):
            nonlocal selected
            if argv[1:3] == ["account", "select"]:
                selected = argv[argv.index("--account") + 1]
            if argv[1:3] == ["account", "list"]:
                return _ok({"codex": {"activeAccountId": selected}})
            if argv[1:3] == ["orchestration", "worker-start"]:
                requests.append(argv[argv.index("--retry-request") + 1])
                handle = workers.setdefault(requests[-1], f"worker-{len(workers)}")
                return _ok({"dispatchId": handle, "accountId": selected,
                            "effects": [{"kind": "terminal", "role": "agent", "id": handle}]})
            return _ok({"terminal": {"connected": True}})

        def runner(argv, timeout):
            if argv[1:3] == ["terminal", "close"] and requests and selected == "previous" and not failed:
                failed.append(argv[4])
                return fail("terminal_handle_stale")
            return paired(argv, timeout)

        paired.runner = command
        machine = self.machine('orca_route = ["codex"]\n')

        def start():
            return launch_worker(Orca(runner, environment="pc"), self.accounts, machine, Seat("pc", "acct", ROUTE, "normal"),
                                 run="run_fleet", worktree="/w", brief=self.brief, title="coder", request="same")

        with self.assertRaisesRegex(OrcaError, "terminal_handle_stale"):
            start()
        self.assertEqual((failed, start().terminal), (["scratch"], "worker-0"))
        self.assertEqual((len(workers), len(requests)), (1, 2))
        self.assertEqual(requests[0], requests[1])
