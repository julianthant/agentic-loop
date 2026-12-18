import json
import tempfile
import unittest
from dataclasses import asdict, replace
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fleet.github.client import GitHubError
from fleet.loop.decide import Ticket
from fleet.loop.run import ladder
from fleet.post_signature import FLEET, signed
from fleet.loop.run.inputs import TrackingError
from fleet.loop.run.rounds import ROUND_LIMIT, plan
from fleet.store import LeaseSession, open_project
from fleet.store.ladder import clear_ladder, ladder_steps
from fleet.store.tickets import TicketRound

from . import test_rounds as base
from .support import REPO, FakeTracking, row

SHA = "a" * 40
BASE = ROUND_LIMIT - ladder.ADVISED_ROUNDS


def round_at(state="ci_failed", *, tier="normal", ci=ROUND_LIMIT, fix=0, **fields):
    failure = json.dumps({"head": SHA, "run": [101, 1]}) if state == "ci_failed" else None
    values = {"repository": REPO, "issue": 1, "state": state, "head_sha": SHA, "branch": "task/a",
              "worktree": "/w", "ci_rounds": ci, "tier": tier, "updated_at": 100.0, "host": "mac",
              "dispatch": "ctx_1", "terminal": "term_1", "blocked": None, "notes": "checks:\nboom",
              "fix_rounds": fix, "coder_route": "codex/gpt/high", "failure": failure}
    return TicketRound(**(values | fields))


def comment(body, at=200, url="https://github.com/example/1#c"):
    return {"body": body, "author_association": "OWNER", "html_url": url,
            "created_at": datetime.fromtimestamp(at, timezone.utc).isoformat()}


class NextStepTest(unittest.TestCase):
    def test_a_round_below_its_limit_has_no_step(self):
        self.assertIsNone(ladder.next_step(round_at(ci=ROUND_LIMIT - 1), None, ROUND_LIMIT))

    def test_first_limit_on_a_tier_asks_for_advice(self):
        self.assertEqual(ladder.next_step(round_at(), None, ROUND_LIMIT), "advise")
        self.assertEqual(ladder.next_step(round_at("fix", ci=0, fix=ROUND_LIMIT), None, ROUND_LIMIT), "advise")

    def test_spent_advice_promotes_normal_and_ends_hard(self):
        self.assertEqual(ladder.next_step(round_at(), "advised", ROUND_LIMIT), "promote")
        self.assertEqual(ladder.next_step(round_at(tier="hard"), "advised", ROUND_LIMIT), "fail")
        self.assertEqual(ladder.next_step(round_at(tier="hard"), "failed", ROUND_LIMIT), "fail")

    def test_blocked_gate_and_landing_rounds_are_not_on_the_ladder(self):
        for state in (round_at(blocked="Waiting on: operator"), round_at(source="gate"),
                      round_at("landing_retry")):
            with self.subTest(state=state.state):
                self.assertIsNone(ladder.next_step(state, None, ROUND_LIMIT))

    def test_switch_defaults_on(self):
        self.assertTrue(ladder.enabled({}))
        self.assertFalse(ladder.enabled({"failure_ladder": False}))


class ReportTest(unittest.TestCase):
    def test_report_names_rounds_links_diagnoses_and_blocked_tickets(self):
        steps = {"normal": {"tier": "normal", "ci_rounds": 3, "fix_rounds": 2, "last": "https://ci/1"},
                 "hard": {"tier": "hard", "ci_rounds": 5, "fix_rounds": 0, "last": "https://ci/2"}}
        body = ladder.report(1, "hard", SHA, steps, ["https://d/1", "https://d/2"], [(REPO, 4), ("o/x", 9)])
        lines = body.splitlines()
        self.assertEqual(lines[0], ladder.headline(1, "hard", SHA))
        self.assertIn("- normal: 3 red CI rounds, 2 FIX rounds; last failure https://ci/1", lines)
        self.assertIn("- hard: 5 red CI rounds, 0 FIX rounds; last failure https://ci/2", lines)
        self.assertIn("- https://d/2", lines)
        self.assertIn(f"Blocked behind this ticket: {REPO}#4, o/x#9", lines)
        self.assertIn("`failed`", body)

    def test_report_says_none_when_nothing_is_blocked_or_diagnosed(self):
        body = ladder.report(1, "hard", SHA, {}, [], [])
        self.assertIn("Diagnoses: none", body)
        self.assertIn("Blocked behind this ticket: none", body)


def ticket(labels=frozenset()):
    return Ticket(1, True, "In Progress", None, labels=frozenset(labels), type="Task")


class PlanFlagTest(unittest.TestCase):
    def test_failed_label_holds_the_round_without_a_flag_or_a_start(self):
        self.assertEqual(plan({1: ticket({ladder.FAILED_LABEL})}, {1: round_at()}, []), ([], [], []))


class ClimbCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.database = Path(directory.name) / "project.sqlite3"
        self.project = SimpleNamespace(repository=REPO, database=self.database, base_branch="main")
        self.tracking = FakeTracking([row(status="In Progress"), row(2, status="Todo")])
        self.tracking.rows[1]["blocked_by"] = [{"number": 1, "state": "OPEN",
                                                 "repository": {"nameWithOwner": REPO}}]
        self.tracking.commit_runs = lambda repo, sha: {}
        self.loop = SimpleNamespace(machine={"failure_ladder": True}, tracking=self.tracking, log=print)
        self.posted = []
        self.enterContext(patch("fleet.loop.run.ladder.GitHub", return_value=SimpleNamespace(
            comment=lambda repo, number, body, *, by: self.posted.append((number, signed(body, by))) or "https://c/1")))
        self.resets = []

    def seed(self, state):
        values = asdict(state)
        with open_project(self.database) as store, store._connection:
            store._connection.execute(
                f"INSERT OR REPLACE INTO tickets ({', '.join(values)}) VALUES ({', '.join('?' * len(values))})",
                tuple(values.values()))
            return store.ticket_round(REPO, 1)

    def current(self):
        with open_project(self.database) as store:
            return store.ticket_round(REPO, 1), ladder_steps(store, 1)

    def reset(self, loop, project, state):
        self.resets.append(state)

    def climb(self, state):
        ladder.climb(self.reset, self.loop, self.project, state)
        return self.current()


class ClimbTest(ClimbCase):
    def test_first_limit_lowers_both_counts_and_asks_the_coder_to_escalate(self):
        state, steps = self.climb(self.seed(round_at()))
        self.assertEqual((state.ci_rounds, state.fix_rounds), (BASE, BASE))
        self.assertIn("fleet escalate 1 --reason", state.notes)
        self.assertIn("boom", state.notes)
        self.assertEqual(steps["normal"]["step"], "advised")
        self.assertEqual(len(self.resets), 1)
        self.assertEqual(plan({1: ticket()}, {1: state}, [])[1][0].kind, "ci_retry")

    def test_repeating_a_step_changes_nothing_more(self):
        state = self.seed(round_at())
        self.climb(state)
        once = self.current()
        self.climb(state)
        self.assertEqual(self.current(), once)

    def test_spent_normal_budget_promotes_with_fresh_counts(self):
        advised, _ = self.climb(self.seed(round_at()))
        spent = self.seed(replace(advised, state="fix", fix_rounds=ROUND_LIMIT, notes="finding"))
        state, steps = self.climb(spent)
        self.assertEqual((state.tier, state.ci_rounds, state.fix_rounds, state.state), ("hard", 0, 0, "fix"))
        self.assertEqual(steps["normal"]["step"], "promoted")
        self.assertEqual(steps["normal"]["fix_rounds"], ladder.ADVISED_ROUNDS)
        self.assertEqual(plan({1: ticket()}, {1: state}, [])[1][0].tier, "hard")
        self.assertEqual(self.posted, [])

    def test_spent_hard_budget_ends_the_ticket_once(self):
        self.tracking.rows[0]["comments"] = [comment("Diagnosis: round 2\nTier: top", url="https://d/2")]
        advised, _ = self.climb(self.seed(round_at(tier="hard")))
        spent = self.seed(replace(advised, ci_rounds=ROUND_LIMIT))
        state, steps = self.climb(spent)
        self.assertEqual(steps["hard"]["step"], "failed")
        self.assertEqual(state.ci_rounds, ROUND_LIMIT)
        [(number, body)] = self.posted
        self.assertEqual(number, 1)
        self.assertTrue(body.endswith(f"\n\n{FLEET}"))
        self.assertIn("https://d/2", body)
        self.assertIn(f"{REPO}#2", body)
        self.assertIn(f"https://github.com/{REPO}/actions/runs/101", body)
        self.assertIn(ladder.FAILED_LABEL, {label["name"] for label in self.tracking.rows[0]["labels"]})
        self.tracking.rows[0]["comments"].append(comment(body))
        self.climb(spent)
        self.assertEqual(len(self.posted), 1)
        self.assertEqual(plan({1: ticket({ladder.FAILED_LABEL})}, {1: state}, []), ([], [], []))

    def test_switch_off_keeps_the_old_limit(self):
        self.loop.machine = {"failure_ladder": False}
        state = self.seed(round_at())
        self.assertEqual(self.climb(state), (state, {}))
        self.assertEqual(len(self.resets), 1)

    def test_manual_reset_restarts_the_ladder_on_that_tier(self):
        advised, _ = self.climb(self.seed(round_at()))
        spent = self.seed(replace(advised, ci_rounds=ROUND_LIMIT))

        def manual(loop, project, state):
            with open_project(self.database) as store:
                store.reset_round_ci_count(state, notes=state.notes)

        ladder.climb(manual, self.loop, self.project, spent)
        state, steps = self.current()
        self.assertEqual((state.ci_rounds, state.tier, steps), (0, "normal", {}))

    def test_superseded_round_before_fail_posts_no_comment_or_label(self):
        session = LeaseSession("ctx_2", "term_2", "mac", "acct-mac", "claude/opus/medium", "hard")

        def reset_round(spent):
            self.seed(replace(spent, ci_rounds=0, updated_at=spent.updated_at + 1))

        def delete_round(_):
            with open_project(self.database) as store:
                store.forget_ticket_round(REPO, 1)

        def lease_round(_):
            with open_project(self.database) as store:
                store.open_lease(1, "coder", repository=REPO, stage="Coding", session=session)

        def clear_step(_):
            with open_project(self.database) as store:
                clear_ladder(store, 1, "hard")

        real_next_step = ladder.next_step
        for name, supersede in (("reset", reset_round), ("deleted", delete_round),
                                ("leased", lease_round), ("cleared", clear_step)):
            with self.subTest(case=name):
                self.database = self.database.with_name(f"{name}.sqlite3")
                self.project = SimpleNamespace(repository=REPO, database=self.database, base_branch="main")
                self.posted.clear()
                self.tracking.rows[0].pop("labels", None)
                advised, _ = self.climb(self.seed(round_at(tier="hard")))
                spent = self.seed(replace(advised, ci_rounds=ROUND_LIMIT))

                def race(*args, _supersede=supersede, _spent=spent):
                    _supersede(_spent)
                    return real_next_step(*args)

                with patch.object(ladder, "next_step", side_effect=race):
                    ladder.climb(self.reset, self.loop, self.project, spent)
                self.assertEqual(self.posted, [])
                self.assertNotIn(ladder.FAILED_LABEL, {label["name"] for label in self.tracking.rows[0].get("labels", [])})
                _, steps = self.current()
                self.assertNotEqual((steps.get("hard") or {}).get("step"), "failed")

    def test_leased_round_is_not_failed_by_climb(self):
        advised, _ = self.climb(self.seed(round_at(tier="hard")))
        spent = self.seed(replace(advised, ci_rounds=ROUND_LIMIT))
        session = LeaseSession("ctx_2", "term_2", "mac", "acct-mac", "claude/opus/medium", "hard")
        with open_project(self.database) as store:
            store.open_lease(1, "coder", repository=REPO, stage="Coding", session=session)
        _, steps = self.climb(spent)
        self.assertEqual(self.posted, [])
        self.assertNotIn(ladder.FAILED_LABEL, {label["name"] for label in self.tracking.rows[0].get("labels", [])})
        self.assertEqual(steps["hard"]["step"], "advised")

    def test_failure_retry_finishes_comment_and_label_without_recounting(self):
        advised, _ = self.climb(self.seed(round_at(tier="hard")))
        spent = self.seed(replace(advised, ci_rounds=ROUND_LIMIT))
        expected = ROUND_LIMIT + ladder.ADVISED_ROUNDS

        def fail_comment(*args, by):
            raise GitHubError("temporary GitHub failure")

        with patch("fleet.loop.run.ladder.GitHub", return_value=SimpleNamespace(comment=fail_comment)):
            with self.assertRaises(GitHubError):
                ladder.climb(self.reset, self.loop, self.project, spent)
        _, steps = self.current()
        self.assertEqual((steps["hard"]["step"], steps["hard"]["ci_rounds"]), ("failed", expected))
        self.assertEqual(self.posted, [])
        self.assertNotIn(ladder.FAILED_LABEL, {label["name"] for label in self.tracking.rows[0].get("labels", [])})

        with patch.object(self.tracking, "write_labels", side_effect=TrackingError("label write failed")):
            with self.assertRaises(TrackingError):
                ladder.climb(self.reset, self.loop, self.project, spent)
        [(number, body)] = self.posted
        self.assertEqual(number, 1)
        self.assertNotIn(ladder.FAILED_LABEL, {label["name"] for label in self.tracking.rows[0].get("labels", [])})
        self.tracking.rows[0]["comments"] = [comment(body)]

        _, steps = self.climb(spent)
        self.assertEqual(len(self.posted), 1)
        self.assertIn(ladder.FAILED_LABEL, {label["name"] for label in self.tracking.rows[0]["labels"]})
        self.assertEqual((steps["hard"]["step"], steps["hard"]["ci_rounds"]), ("failed", expected))


class ScreenTest(ClimbCase):
    def flags(self, state):
        return [{"repository": REPO, "issue": 1, "tier": state.tier, "condition": "ci-round", "at": 1,
                 "reason": "stuck: 3 red CI rounds"},
                {"repository": REPO, "issue": 1, "tier": state.tier, "condition": "idle-round", "at": 1,
                 "reason": "idle"}]

    def test_limit_flags_leave_the_decision_list_while_the_ladder_is_on(self):
        state = round_at()
        kept = ladder.screen(self.loop, self.project, {1: state}, self.flags(state))
        self.assertEqual([flag["condition"] for flag in kept], ["idle-round"])
        self.loop.machine = {"failure_ladder": False}
        self.assertEqual(ladder.screen(self.loop, self.project, {1: state}, self.flags(state)), self.flags(state))

    def test_hard_after_advice_flag_ends_the_ticket_instead_of_a_decision(self):
        submitted = []
        self.loop.jobs = SimpleNamespace(submit=lambda key, work, **kwargs: submitted.append(work))
        self.loop.paused = False
        flag = {"repository": REPO, "issue": 1, "tier": "hard", "condition": "after-advice", "at": 7,
                "reason": "stuck after advice: 2 rounds"}
        self.assertEqual(ladder.screen(self.loop, self.project, {}, [flag]), [])
        [work] = submitted
        work()
        [(_, body)] = self.posted
        self.assertIn("stuck after advice: 2 rounds", body)
        self.assertIn(ladder.FAILED_LABEL, {label["name"] for label in self.tracking.rows[0]["labels"]})


class LoopLadderTest(base.RoundCase):
    def setUp(self):
        super().setUp()
        self.loop.machine = self.loop.machine | {"failure_ladder": True}

    def test_third_red_round_starts_an_escalating_coder_without_a_decision(self):
        owner, results = None, []
        for index in range(1, 4):
            sha = str(index) * 40
            self.push(sha, owner=owner)
            self.runs(base.run(sha))
            for _ in range(4):
                results.append(self.check())
            [lease] = self.leases()
            owner = (lease.session.dispatch, lease.session.terminal)
        self.assertEqual([entry for result in results for entry in result["decisions"]], [])
        self.assertEqual((self.ticket().state, self.ticket().ci_rounds), ("coding", BASE))
        self.assertEqual(len(self.starts()), 3)
        self.assertIn("fleet escalate 1 --reason", self.starts()[-1]["brief"])
        self.assertIn(base.FAILURE, self.starts()[-1]["brief"])


class PromotedParkTest(base.RoundCase):
    def test_a_promoted_round_closes_the_parked_lower_tier_coder_instead_of_waking_it(self):
        original = self.make_parkable()
        self.push()
        with open_project(self.project.database) as store, store._connection:
            store._connection.execute("UPDATE tickets SET tier = 'hard' WHERE issue = 1")
        self.runs(base.run())
        for _ in range(4):
            self.check()
        calls = self.orcas["mac"].calls
        self.assertEqual([fields for verb, fields in calls if verb == "send_mail"], [])
        self.assertIn(("close_terminal", {"terminal": original.terminal}), calls)
