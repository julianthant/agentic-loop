from types import SimpleNamespace
from unittest import TestCase

from fleet.loop.run import parked_wait
from fleet.store import open_project

from .support import MACHINE, REPO, quiet_pull
from .test_rounds import RoundCase

MINUTE = 60
HOLD = "Waiting on: operator to choose a window"
AGAIN = "Waiting on: operator to name the vendor"


class ParkedWaitClockTest(RoundCase):
    def park(self, wait=HOLD, owner=None):
        if not self.progress.exists():
            self.progress.write_text("Parked on the operator.\n", encoding="utf-8")
        self.assertEqual(self.invoke("--blocked", wait, owner=owner)[0], 0)

    def age(self, minutes):
        with open_project(self.project.database) as store, store._connection as db:
            db.execute("UPDATE tickets SET updated_at = updated_at - ? WHERE blocked IS NOT NULL", (minutes * MINUTE,))

    def later(self, minutes):
        self.age(minutes)
        for _ in range(4):
            result = self.check()
        return [flag["reason"] for flag in result["decisions"] if flag["issue"] == 1]

    def cleared(self):
        with open_project(self.project.database) as store:
            return parked_wait.cleared_waits(store, REPO)

    def test_an_overdue_operator_wait_starts_one_round_in_the_same_worktree_with_the_clock_brief(self):
        self.progress.write_text("Chose the parser layout.\n", encoding="utf-8")
        self.park()
        self.assertEqual(self.later(29), [HOLD])
        self.assertEqual(self.starts(), [])
        self.assertEqual(self.later(2), [])
        [started] = self.starts()
        self.assertEqual(started["worktree"], str(self.worktree.resolve()))
        brief = started["brief"]
        self.assertIn("Chose the parser layout.", brief)
        self.assertIn("No answer arrived in 30 minutes", brief)
        self.assertIn("record the decision and its reason in progress.md", brief)
        self.assertIn("unless it is a sign-in, a live run on real data, a production release or an operator preview", brief)
        self.assertIn("end it with a clean report", brief)
        self.assertNotIn("Task CI failed", brief)
        self.assertIn("Standing rulings", brief)
        self.assertIn("Acceptance status", brief)
        self.assertLess(brief.index("Standing rulings"), brief.index(parked_wait.HEAD))
        self.assertIsNone(self.ticket().blocked)
        self.assertEqual(len(self.leases()), 1)
        [cleared] = self.cleared().values()
        self.assertEqual(cleared["wait"], HOLD)
        self.assertTrue(cleared["request"].startswith(f"fleet:{REPO}#1:wait-clock:ctx_old_1:"))

    def test_a_second_operator_park_is_listed_with_both_waits_and_not_restarted(self):
        self.park()
        self.later(31)
        [lease] = self.leases()
        self.park(AGAIN, owner=(lease.session.dispatch, lease.session.terminal))
        [reason] = self.later(31)
        self.assertIn(AGAIN, reason)
        self.assertIn(HOLD, reason)
        self.assertEqual(self.later(60), [reason])
        self.assertEqual((len(self.starts()), self.leases()), (1, []))

    def test_a_cleared_wait_resumes_once_after_a_loop_restart(self):
        self.park()
        self.age(31)
        self.check()
        self.assertTrue(self.ticket().notes.startswith(parked_wait.HEAD))
        self.loop = type(self.loop)([self.project], self.tracking, self.orcas, self.accounts, MACHINE,
                                    run="run_fleet", clock=self.clock, jobs=self.jobs, log=self.logs.append,
                                    read_usage=self.read_usage, pull=quiet_pull)
        self.later(1)
        self.later(1)
        self.assertEqual((len(self.starts()), len(self.leases())), (1, 1))

    def stays(self, wait):
        self.park(wait)
        self.assertEqual(self.later(90), [wait])
        self.assertEqual((self.starts(), self.cleared()), ([], {}))

    def test_a_person_only_wait_stays_with_the_operator(self):
        self.stays("Waiting on: operator sign-in to the vendor portal")

    def test_a_wait_that_names_another_issue_stays_with_the_operator(self):
        self.stays("Waiting on: operator ruling on #7")

    def test_a_zero_setting_a_paused_loop_and_a_held_ticket_start_nothing(self):
        self.park()
        self.loop.machine = MACHINE | {"wait_minutes": 0}
        self.assertEqual(self.later(90), [HOLD])
        self.loop.machine, self.loop.paused = MACHINE, True
        self.later(90)
        self.loop.paused = False
        self.tracking.rows[0]["labels"] = [{"name": "held"}]
        self.later(90)
        self.assertEqual((self.starts(), self.cleared()), ([], {}))
        self.tracking.rows[0]["labels"] = []
        self.later(1)
        self.assertEqual(len(self.starts()), 1)


def state(blocked=HOLD, *, notes=None, dispatch="ctx_b", resume_rounds=0, updated_at=0.0, kind="coding"):
    return SimpleNamespace(state=kind, blocked=blocked, notes=notes, dispatch=dispatch,
                           resume_rounds=resume_rounds, updated_at=updated_at)


class ParkedWaitDecisionTest(TestCase):
    def test_an_overdue_operator_wait_is_cleared_and_a_cleared_one_resumes(self):
        self.assertIsNone(parked_wait.verdict(state(), False, None, 29 * MINUTE, 30))
        self.assertEqual(parked_wait.verdict(state(), False, None, 30 * MINUTE, 30), "clear")
        clocked = state(notes=parked_wait.clock_text(30))
        self.assertEqual(parked_wait.verdict(clocked, False, None, 0, 30), "resume")

    def test_a_second_park_after_a_clocked_round_is_a_repeat(self):
        first = {"dispatch": "ctx_a", "wait": HOLD}
        self.assertEqual(parked_wait.verdict(state(AGAIN, resume_rounds=1), False, first, 0, 30), "repeat")
        self.assertEqual(parked_wait.verdict(state(AGAIN), False, first, 30 * MINUTE, 30), "clear")

    def test_exempt_waits_and_settings_get_no_verdict(self):
        for blocked in ("Waiting on: operator sign-in", "Waiting on: issue:2", "Waiting on: ci",
                        "Waiting on: review", "Waiting on: operator to rule on #4", None):
            with self.subTest(blocked=blocked):
                self.assertIsNone(parked_wait.verdict(state(blocked), False, None, 90 * MINUTE, 30))
        self.assertIsNone(parked_wait.verdict(state(), True, None, 90 * MINUTE, 30))
        self.assertIsNone(parked_wait.verdict(state(), False, None, 90 * MINUTE, 0))
        self.assertIsNone(parked_wait.verdict(state(kind="ci_failed"), False, None, 90 * MINUTE, 30))
