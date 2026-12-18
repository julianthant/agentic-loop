import io
import os
from contextlib import redirect_stdout
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch

from fleet.cli import main
from fleet.loop.decide import HOLD_LABEL
from fleet.loop.mail.settle import settle_by_hand
from fleet.loop.run.backstop import SETTLED_WAIT_SECONDS
from fleet.loop.run.inputs import TrackingError
from fleet.store import DecisionsStore, LeaseSession, open_project
from tests.loop.run.support import LoopCase, REPO, ROUTE, row

from .test_rounds import RoundCase

OPERATOR_WAIT = "Waiting on: operator to select the correct base"


class ParkedWaitBackstopTest(RoundCase):
    def setUp(self):
        super().setUp()
        self.loop.machine = self.loop.machine | {"wait_minutes": 0}
        self.decisions = DecisionsStore(self.accounts.path)

    def park(self, reason):
        code, output = self.invoke("--blocked", reason)
        self.assertEqual(code, 0, output)
        self.clock.now = self.ticket().updated_at + 961
        self.check()

    def subjects(self):
        return [decision.subject for decision in self.decisions.list_decisions()]

    def settle(self):
        [decision] = self.decisions.list_decisions()
        self.assertTrue(settle_by_hand(self.decisions, decision.message_id, "parked on purpose", [].append,
                                       now=self.clock.now))
        return decision

    def test_a_settled_parked_wait_stays_off_for_the_next_two_checks(self):
        self.park(OPERATOR_WAIT)
        self.assertEqual(self.subjects(), [f"#1 {OPERATOR_WAIT}"])
        self.settle()
        for _ in range(2):
            self.clock.now += 60
            self.check()
            self.assertEqual(self.subjects(), [])

    def test_a_round_that_moves_republishes_the_item(self):
        self.park(OPERATOR_WAIT)
        settled = self.settle()
        self.check()
        self.assertEqual(self.subjects(), [])
        self.open_lease(age=0)
        self.park(OPERATOR_WAIT)
        [decision] = self.decisions.list_decisions()
        self.assertNotEqual(decision.message_id, settled.message_id)
        self.assertEqual(decision.subject, f"#1 {OPERATOR_WAIT}")

    def test_a_settled_wait_that_outlives_the_stated_age_reappears(self):
        self.park(OPERATOR_WAIT)
        settled = self.settle()
        self.check()
        self.clock.now += SETTLED_WAIT_SECONDS - 1
        self.check()
        self.assertEqual(self.subjects(), [])
        self.clock.now += 2
        self.check()
        self.assertEqual([decision.message_id for decision in self.decisions.list_decisions()], [settled.message_id])

    def test_the_first_check_after_the_stated_age_shows_the_item_again(self):
        self.park(OPERATOR_WAIT)
        settled = self.settle()
        self.clock.now += SETTLED_WAIT_SECONDS + 24 * 3600
        self.check()
        self.assertEqual([decision.message_id for decision in self.decisions.list_decisions()], [settled.message_id])

    def test_a_settled_stuck_round_with_no_recorded_wait_keeps_surfacing(self):
        reason = "Waiting for the dependency owner"
        self.park(reason)
        self.settle()
        self.check()
        self.assertEqual(self.subjects(), [f"#1 {reason}"])

    def test_a_settled_dependency_wait_holds_through_a_missing_sample_and_a_changed_unresolved_list(self):
        reason = "Waiting on: ticket:other/project#4, ticket:unknown/project#3"
        self.assertEqual(self.invoke("--blocked", reason)[0], 0)
        resolved = {}
        fresh_issue = self.tracking.fresh_issue

        def lookup(repo, number):
            if (repo, number) in resolved:
                return row(number, status="In Progress") | {"state": resolved[repo, number]}
            if repo in ("other/project", "unknown/project"):
                raise TrackingError(f"no fresh issues for {repo}")
            return fresh_issue(repo, number)

        def restart_checks():
            self.loop._blocker_samples.clear()
            for _ in range(2):
                self.check()
                self.assertEqual(self.subjects(), [])

        with patch.object(self.tracking, "fresh_issue", side_effect=lookup):
            self.check()
            self.check()
            self.assertEqual(self.subjects(), [f"#1 {reason} (unresolved: other/project#4, unknown/project#3)"])
            settled = self.settle()
            restart_checks()
            resolved["other/project", 4] = "open"
            restart_checks()
            self.clock.now += SETTLED_WAIT_SECONDS
            self.check()
            self.check()
        self.assertEqual([decision.message_id for decision in self.decisions.list_decisions()], [settled.message_id])


class LeasedStepWaitBackstopTest(LoopCase):
    def setUp(self):
        super().setUp()
        self.decisions = DecisionsStore(self.accounts.path)
        self.tracking.rows = [row(status="In Progress") | {"comments": []}]
        self.tracking.branch_heads["task/a"] = "a" * 40
        self.session = LeaseSession("ctx_coder", "pane-coder", "mac", "acct-mac", ROUTE, "normal")
        with open_project(self.project.database, clock=self.clock) as store:
            store.open_lease(1, "coder", repository=REPO, stage="Coding", session=self.session)

    def track(self, step):
        def api(route, body=None, **query):
            if route == "cards":
                self.tracking.write_card(query["repo"], query["number"], body["field"], body["value"])
            return {}

        env = {"FLEET_REPO": REPO, "FLEET_ISSUE": "1", "FLEET_ROLE": "coder", "FLEET_API_URL": "http://tracking.test",
               "FLEET_DISPATCH_ID": self.session.dispatch, "ORCA_TERMINAL_HANDLE": self.session.terminal}
        with patch.dict(os.environ, env), patch("fleet.cli.track.api", side_effect=api):
            self.assertEqual(main(["track", "--state", "Waiting", "--step", step]), 0)

    def fix(self, sha):
        at = datetime.fromtimestamp(self.clock(), timezone.utc).isoformat()
        self.tracking.rows[0]["comments"].append(
            {"body": f"REVIEW VERDICT: FIX {sha * 40}\nTier: normal\nFindings.", "author_association": "OWNER",
             "created_at": at})
        self.clock.now += 1

    def checks(self, count=2):
        for _ in range(count):
            with open_project(self.project.database, clock=self.clock) as store:
                store.update_lease(1, "coder", dispatch=self.session.dispatch, terminal=self.session.terminal)
            self.check()

    def test_a_settled_fix_flag_returns_when_only_the_card_step_changes(self):
        self.track(OPERATOR_WAIT)
        for sha in "abc":
            self.fix(sha)
        self.checks()
        [stuck] = self.decisions.list_decisions()
        self.assertEqual(stuck.subject, "#1 stuck: 3 FIX rounds")
        self.assertTrue(settle_by_hand(self.decisions, stuck.message_id, "parked on purpose", [].append,
                                       now=self.clock.now))
        self.checks()
        self.assertEqual(self.decisions.list_decisions(), [])
        self.track("Waiting on: operator to approve the new schema")
        self.checks()
        self.assertEqual([decision.message_id for decision in self.decisions.list_decisions()], [stuck.message_id])


class SettledFlagKindsTest(RoundCase):
    CASES = ("fix", "after_advice", "ci_round", "stale_wait", "dependency_resume", "unavailable_sample")

    def setUp(self):
        super().setUp()
        self.decisions = DecisionsStore(self.accounts.path)
        self.loop.paused = True

    def stuck(self):
        return [decision for decision in self.decisions.list_decisions()
                if decision.kind == "stuck" and decision.subject.startswith("#1 ")]

    def checks(self, count=2):
        for _ in range(count):
            for lease in [lease for lease in self.leases() if lease.role == "coder"]:
                with open_project(self.project.database, clock=self.clock) as store:
                    store.update_lease(1, "coder", dispatch=lease.session.dispatch, terminal=lease.session.terminal)
            self.check()

    def settle(self, message_id):
        with (patch("fleet.cli.export_environment", return_value=None),
              patch("fleet.cli.start.controls", return_value=SimpleNamespace(accounts=self.accounts)),
              patch.dict(os.environ, {"ORCA_AGENT_LAUNCH_TOKEN": ""}), redirect_stdout(io.StringIO())):
            self.assertEqual(main(["decisions", "settle", message_id, "--reason", "parked on purpose"]), 0)

    def track(self, step):
        def api(route, body=None, **query):
            if route == "cards":
                self.tracking.write_card(query["repo"], query["number"], body["field"], body["value"])
            return {}

        env = {"FLEET_REPO": REPO, "FLEET_ISSUE": "1", "FLEET_ROLE": "coder", "FLEET_API_URL": self.url,
               "FLEET_DISPATCH_ID": "ctx_track", "ORCA_TERMINAL_HANDLE": "term_track"}
        with patch.dict(os.environ, env), patch("fleet.cli.track.api", side_effect=api):
            self.assertEqual(main(["track", "--state", "Waiting", "--step", step]), 0)

    def coder(self, tier):
        with open_project(self.project.database, clock=self.clock) as store:
            store.delete_lease(1, "coder")
            store.open_lease(1, "coder", repository=REPO, stage="Coding",
                             session=LeaseSession("ctx_coder", "pane-coder", "mac", "acct-mac", ROUTE, tier))
        self.tracking.rows[0]["comments"] = []
        self.tracking.branch_heads["task/a"] = "a" * 40
        self.track(OPERATOR_WAIT)

    def comment(self, body):
        at = datetime.fromtimestamp(self.clock(), timezone.utc).isoformat()
        self.tracking.rows[0]["comments"].append({"body": body, "author_association": "OWNER", "created_at": at})
        self.clock.now += 1

    def fix(self, sha, tier):
        self.comment(f"REVIEW VERDICT: FIX {sha * 40}\nTier: {tier}\nFindings.")

    def arrange_fix(self):
        self.coder("normal")
        for sha in "abc":
            self.fix(sha, "normal")
        self.checks()
        return "stuck: 3 FIX rounds"

    def arrange_after_advice(self):
        self.coder("hard")
        self.comment("Escalation 1: tests keep failing")
        self.comment("Diagnosis: round 1\nTier: top\n\nCause.")
        self.fix("b", "hard")
        self.fix("c", "hard")
        self.checks()
        return "stuck after advice: 2 rounds"

    def arrange_ci_round(self):
        self.assertEqual(self.invoke("--blocked", OPERATOR_WAIT)[0], 0)
        self.clock.now = self.ticket().updated_at + 961
        self.checks()
        return OPERATOR_WAIT

    def arrange_stale_wait(self):
        reason = "Waiting on: issue:2"
        self.assertEqual(self.invoke("--blocked", reason)[0], 0)
        self.tracking.rows.append(row(2, status="In Progress") | {"state": "closed"})
        self.open_lease(age=0)
        with open_project(self.project.database) as store, store._connection as connection:
            connection.execute("UPDATE tickets SET blocked = ? WHERE issue = 1", (reason,))
        self.checks()
        return "which has closed"

    def arrange_dependency_resume(self):
        self.assertEqual(self.invoke("--blocked", "Waiting on: issue:2")[0], 0)
        self.tracking.rows.extend([row(2, status="In Progress") | {"state": "closed"}, row(3, status="In Progress")])
        self.tracking.rows[0]["blocked_by"].append({"number": 3, "state": "OPEN", "repository": {"nameWithOwner": REPO}})
        self.checks()
        return "#3"

    def arrange_unavailable_sample(self):
        reason = "Waiting on: ticket:unknown/project#3"
        self.assertEqual(self.invoke("--blocked", reason)[0], 0)
        fresh_issue = self.tracking.fresh_issue

        def lookup(repo, number):
            if repo == "unknown/project":
                raise TrackingError("no fresh issues for unknown/project")
            return fresh_issue(repo, number)

        self.enterContext(patch.object(self.tracking, "fresh_issue", side_effect=lookup))
        self.checks(3)
        return "(unresolved: unknown/project#3)"

    def settled_until_the_step_changes(self, kind):
        expected = getattr(self, f"arrange_{kind}")()
        [stuck] = self.stuck()
        self.assertIn(expected, stuck.subject)
        self.settle(stuck.message_id)
        for _ in range(2):
            self.checks(1)
            self.assertEqual(self.stuck(), [])
        self.track("Waiting on: operator to approve the new schema")
        self.checks()
        self.assertEqual([decision.message_id for decision in self.stuck()], [stuck.message_id])

    def test_a_settled_dependency_resume_holds_while_its_blocker_list_shrinks(self):
        self.assertEqual(self.invoke("--blocked", "Waiting on: issue:2")[0], 0)
        self.tracking.rows.extend([row(2, status="In Progress") | {"state": "closed"},
                                   row(3, status="In Progress"), row(4, status="In Progress")])
        self.tracking.rows[0]["blocked_by"].extend(
            {"number": number, "state": "OPEN", "repository": {"nameWithOwner": REPO}} for number in (3, 4))
        self.checks()
        [stuck] = self.stuck()
        self.assertIn("#3", stuck.subject)
        self.settle(stuck.message_id)
        self.checks()
        self.assertEqual(self.stuck(), [])
        self.tracking.rows[2]["state"] = "closed"
        self.tracking.rows[0]["blocked_by"][0]["state"] = "CLOSED"
        self.checks()
        self.assertEqual(self.stuck(), [])

    def test_a_wait_removed_while_the_ticket_is_held_ends_the_settlement(self):
        self.arrange_fix()
        [stuck] = self.stuck()
        self.settle(stuck.message_id)
        self.checks()
        self.assertEqual(self.stuck(), [])
        self.tracking.rows[0]["labels"] = [{"name": HOLD_LABEL}]
        self.tracking.write_card(REPO, 1, "step", None)
        self.checks()
        self.track(OPERATOR_WAIT)
        self.tracking.rows[0]["labels"] = []
        self.checks()
        self.assertEqual([decision.message_id for decision in self.stuck()], [stuck.message_id])


for _kind in SettledFlagKindsTest.CASES:
    setattr(SettledFlagKindsTest, f"test_a_settled_{_kind}_item_holds_until_only_the_step_changes",
            lambda self, kind=_kind: self.settled_until_the_step_changes(kind))
