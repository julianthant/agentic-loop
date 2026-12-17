import json
import unittest
from time import time
from unittest.mock import patch

from fleet.loop.run.actions import Seat, claim_text, worker_start_key
from fleet.store import DecisionsStore, LeaseSession, open_project
from fleet.store.accounts import AccountKey, UsageReading, UsageWindow
from fleet.tracking.api import Project, Tracking
from tests.cli import test_controls as controls
from tests.loop.run.test_actions import WITH_THE_LOOP, seed_round, start_events

REPO, SOL = controls.REPO, controls.SOL


class StartAdmissionTest(unittest.TestCase):
    setUp = controls.ControlsTest.setUp
    orca_at = controls.ControlsTest.orca_at
    read_usage = controls.ControlsTest.read_usage
    fleet = controls.ControlsTest.fleet
    leases = controls.ControlsTest.leases
    live_workers = controls.ControlsTest.live_workers
    starts = controls.ControlsTest.starts

    def claim(self, issue, account="acct-codex", route=SOL):
        card = next(row for row in self.tracking.rows if row["number"] == issue)["card"]
        card["agent"] = {"text": claim_text(Seat("mac", account, route, "hard", "0123456789ab"))}

    def test_project_limit_holds_new_tickets_before_card_writes_but_keeps_existing_rounds(self):
        (self.config / "worker-settings.json").write_text(json.dumps({"accounts": {}, "projects": {REPO: 1}}))
        seed_round(self.database, REPO, 7, "ci_pending")
        code, _, error = self.fleet("start", "8")
        self.assertEqual(code, 75)
        self.assertIn("project ticket limit", error)
        self.assertEqual(self.tracking.cards, [])
        self.assertEqual(self.fleet("start", "7", "--force")[0], 0)

    def test_a_round_with_the_loop_is_refused_with_its_state_and_what_to_do(self):
        for state in WITH_THE_LOOP:
            with self.subTest(state=state):
                seed_round(self.database, REPO, 7, state)
                code, _, err = self.fleet("start", "7")
                self.assertEqual(code, 1)
                self.assertIn(f"#7's round is {state}", err)
                self.assertIn("wait for the loop, or run fleet start 7 --force", err)
                self.assertEqual((self.orca.workers, self.leases(), self.tracking.cards), ([], [], []))

    def test_force_starts_a_round_with_the_loop_and_records_it_in_the_event(self):
        seed_round(self.database, REPO, 7, "ci_pending")
        code, _, err = self.fleet("start", "7", "--force")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual([lease.issue for lease in self.leases()], [7])
        self.assertEqual(start_events(self.database), ["by hand: forced over a ci_pending round"])

    def test_a_round_waiting_for_a_coder_starts_from_its_handoff(self):
        for issue, state, flags in ((7, "fix", ()), (8, "ci_failed", ("--force",))):
            with self.subTest(state=state):
                seed_round(self.database, REPO, issue, state)
                code, _, err = self.fleet("start", str(issue), *flags)
                self.assertEqual((code, err), (0, ""))
                self.assertIn("A session before you stopped: read ", self.starts()[-1]["brief"])
        self.assertEqual(start_events(self.database), ["by hand", "by hand"])

    def test_a_start_from_an_agent_terminal_reruns_in_a_plain_terminal(self):
        before = self.database.read_bytes()
        self.orca.terminal_replies = [(0, '{"issue": 7}\n'), (75, "fleet start: waiting: no seat\n")]
        with patch.dict("os.environ", {"ORCA_AGENT_LAUNCH_TOKEN": "token"}), \
                patch("sys.argv", ["bin/fleet", "start", "7", "--route", SOL]):
            self.assertEqual(self.fleet("start", "7", "--route", SOL), (0, '{"issue": 7}\n', ""))
            self.assertEqual(self.fleet("start", "7", "--route", SOL), (75, "", "fleet start: waiting: no seat\n"))
        [(name, fields), _] = self.orca.calls
        self.assertEqual(name, "terminal_output")
        self.assertEqual(fields["argv"][-8:], ["start", "7", "--route", SOL, "--project", str(self.root.resolve()),
                                              "--tracking", "http://127.0.0.1:8790"])
        self.assertEqual((self.database.read_bytes(), self.tracking.cards), (before, []))

    def test_a_manual_start_on_an_unreserved_claim_does_not_fill_a_full_account(self):
        self.assertEqual(self.fleet("start", "7")[0], 0)
        self.claim(8)
        code, _, err = self.fleet("start", "8")
        self.assertEqual(code, 75)
        self.assertIn("waiting: no free sessions", err)
        self.assertEqual(len(self.orca.workers), 1)
        self.assertEqual([lease.issue for lease in self.leases()], [7])

    def test_a_temporarily_unreachable_account_waits_and_a_permanent_refusal_still_fails(self):
        self.accounts.record_unreachable(AccountKey("mac", "codex", "acct-codex"), at=time() + 1)
        self.claim(8)
        code, _, err = self.fleet("start", "8")
        self.assertEqual(code, 75)
        self.assertIn("fleet start: waiting: unreachable", err)
        self.assertEqual((self.orca.workers, self.orca.starts, self.leases()), ([], {}, []))
        self.assertEqual(self.fleet("start", "99")[0], 1)

    def test_a_seat_held_in_another_served_project_counts_against_the_cap(self):
        other = self.root.parent / "other.sqlite3"
        with open_project(other, accounts={"acct-codex": {"agent": "codex"}}) as store:
            store.open_lease(3, "coder", repository="example-org/other", stage="Coding",
                             session=LeaseSession("ctx_other", "term_other", "mac", "acct-codex", SOL, "normal"))
        served = {REPO: Project(self.database)}
        tracking = Tracking(served | {"example-org/other": Project(other)}, None, accounts_database=self.accounts.path)
        tracking.register_projects()
        self.claim(8)
        code, _, err = self.fleet("start", "8")
        self.assertEqual(code, 75)
        self.assertIn("no free sessions", err)
        self.assertEqual(self.orca.workers, [])
        Tracking(served, None, accounts_database=self.accounts.path).register_projects()
        self.claim(8)
        self.assertEqual(self.fleet("start", "8")[0], 0)

    def test_an_unissued_claim_dispatches_the_effective_route_and_counts_its_family(self):
        with (self.config / "config.toml").open("a", encoding="utf-8") as config:
            config.write('acct-claude = { sessions = { claude = 1 }, opus_as = "sonnet/medium", '
                         'model_stop = { opus = { session = 0 } } }\n')
        self.accounts.record_pass(
            {AccountKey("mac", "claude", "acct-claude"): UsageReading(time(), (UsageWindow("session", 1, None),))},
            now=time(),
        )
        self.claim(7, "acct-claude", controls.OPUS)
        code, _, err = self.fleet("start", "7")
        self.assertEqual((code, err), (0, ""))
        [worker] = self.orca.workers
        [request] = self.orca.starts
        expected = "claude/sonnet/medium"
        self.assertEqual(worker["model"], "sonnet")
        self.assertEqual(self.accounts.check_state(worker_start_key(request))["result"]["route"], expected)
        self.assertEqual(self.leases()[0].session.route, expected)
        self.claim(8, "acct-claude", controls.OPUS)
        code, _, err = self.fleet("start", "8")
        self.assertEqual(code, 75)
        self.assertIn("no free sessions", err)
        self.assertEqual(len(self.orca.workers), 1)

    def test_a_project_outside_the_served_roster_is_a_permanent_refusal(self):
        other = self.root.parent / "other.sqlite3"
        with open_project(other, accounts={"acct-codex": {"agent": "codex"}}):
            pass
        Tracking({"example-org/other": Project(other)}, None, accounts_database=self.accounts.path).register_projects()
        code, _, err = self.fleet("start", "7")
        self.assertEqual(code, 1)
        self.assertIn("tracking does not serve this worker's project", err)
        self.assertNotIn("waiting:", err)
        self.assertEqual(self.orca.workers, [])

    def test_a_same_account_restart_after_an_observed_outage_waits(self):
        self.assertEqual(self.fleet("start", "7")[0], 0)
        [lease] = self.leases()
        self.orca.screens[lease.session.terminal] = ["account/read failed: workspace routing discovery timed out"]
        code, _, err = self.fleet("restart", "7")
        self.assertEqual(code, 75)
        self.assertIn("waiting: the chosen account is unreachable", err)
        self.assertEqual(DecisionsStore(self.accounts.path).list_decisions(), [])
        self.assertEqual(len(self.live_workers()), 1)


if __name__ == "__main__":
    unittest.main()
