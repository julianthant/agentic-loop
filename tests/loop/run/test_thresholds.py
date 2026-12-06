from time import time

from fleet.loop.run import Loop, actions
from fleet.loop.run.inputs import read_ticket
from fleet.store import LeaseSession, open_project
from fleet.store.accounts import AccountKey, UsageReading, UsageWindow

from .support import MACHINE, REPO, ROUTE, LoopCase, row

LIMITS = {"acct-plus": {"one_session": {"session": 85, "weekly_above": 90}}}


class ThresholdMoveTests(LoopCase):
    def setUp(self):
        super().setUp()
        self.loop = Loop([self.project], self.tracking, self.orcas, self.accounts, {**MACHINE, "limits": LIMITS},
                         run="run_fleet", clock=self.clock, jobs=self.jobs, log=self.logs.append)
        self.tracking.rows = [row(1, status="In Progress"), row(2, status="In Progress")]
        self.lease(1, age=300)
        self.lease(2, age=60)

    def usage(self, *names, session=87):
        reading = UsageReading(time(), (UsageWindow("session", session, None), UsageWindow("weekly", 10, None)))
        self.accounts.record_pass({AccountKey("mac", "codex", name): reading for name in names}, now=time())

    def lease(self, issue, *, age):
        session = LeaseSession(f"ctx_{issue}", f"term_{issue}", "mac", "acct-plus", ROUTE, "normal")
        with open_project(self.project.database, clock=lambda: self.clock.now - age) as store:
            store.open_lease(issue, "coder", repository=REPO, stage="Coding", session=session)

    def prompts(self):
        return [fields for name, fields in self.orcas["mac"].calls if name == "send_text"]

    def moves(self, result):
        return [(action["issue"], action["state"]) for action in result["actions"] if action["kind"] == "move"]

    def test_the_newer_session_is_prompted_to_hand_off_once_and_the_oldest_stays(self):
        self.usage("acct-plus", "acct-spare")
        result = self.check()
        self.assertEqual(self.moves(result), [(2, "moving: acct-plus: one session at 5-hour 87% >= 85%")])
        self.assertEqual(result["over_threshold"],
                         [{"agent": "codex", "account": "acct-plus", "reason": "5-hour 87% >= 85%"}])
        self.assertEqual([prompt["terminal"] for prompt in self.prompts()], ["term_2"])
        self.assertIn("fleet handoff", self.prompts()[0]["text"])
        self.check()
        self.assertEqual(len(self.prompts()), 1)

    def test_with_no_free_route_the_ticket_rests_until_a_seat_frees(self):
        self.usage("acct-plus")
        result = self.check()
        [(issue, state)] = self.moves(result)
        self.assertEqual(issue, 2)
        self.assertTrue(state.startswith("resting: acct-plus: one session at 5-hour 87% >= 85%; "), state)
        self.assertEqual(len(self.prompts()), 1)
        self.assertIn("waiting:", self.prompts()[0]["text"])
        self.assertEqual(len(self.leases()), 2)
        self.assertEqual(self.orcas["mac"].workers, [])
        self.check()
        self.assertEqual(len(self.prompts()), 1)
        self.usage("acct-plus", "acct-spare")
        self.assertEqual(self.moves(self.check())[0][1][:7], "moving:")
        self.assertEqual([prompt["terminal"] for prompt in self.prompts()], ["term_2", "term_2"])

    def test_a_resting_session_keeps_its_lease_so_no_dead_session_restart_takes_over(self):
        self.usage("acct-plus")
        self.check()
        for _ in range(4):
            self.clock.now += 5 * 60
            with open_project(self.project.database, clock=self.clock) as store:  # the kept session works on
                store.update_lease(1, "coder", dispatch="ctx_1", terminal="term_1")
            result = self.check()
            self.assertEqual([action["kind"] for action in result["actions"]], ["move"])
        resting = next(lease for lease in self.leases() if lease.issue == 2)
        self.assertLess(self.clock.now - resting.updated_at, 6 * 60)
        self.assertEqual((self.orcas["mac"].workers, len(self.prompts())), ([], 1))

    def test_at_98_percent_the_kept_session_is_told_once_to_write_its_handoff(self):
        self.usage("acct-plus", "acct-spare", session=98)
        result = self.check()
        self.assertIn((1, "last call", "handoff due: acct-plus: 5-hour 98% >= 98%"),
                      [(action["issue"], action["kind"], action["state"]) for action in result["actions"]])
        told = [prompt for prompt in self.prompts() if prompt["terminal"] == "term_1"]
        self.assertEqual(len(told), 1)
        self.assertIn("roadmap/tickets/1/handoff-coder.md", told[0]["text"])
        self.check()
        self.assertEqual(len([prompt for prompt in self.prompts() if prompt["terminal"] == "term_1"]), 1)
        _, info = read_ticket(row(1, status="In Progress"), MACHINE["tiers"])
        brief = actions.worker_brief(self.project, info, restarted=True)
        self.assertIn(str(self.project.root / "roadmap" / "tickets" / "1" / "handoff-coder.md"), brief)
