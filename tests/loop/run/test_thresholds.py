from time import time

from fleet.loop.run import Loop
from fleet.store import LeaseSession, open_project
from fleet.store.accounts import AccountKey, UsageReading, UsageWindow

from .support import MACHINE, REPO, ROUTE, LoopCase, row

LIMITS = {"acct-plus": {"one_session": {"session": 85, "weekly": 90}}}


class ThresholdMoveTests(LoopCase):
    def setUp(self):
        super().setUp()
        self.loop = Loop([self.project], self.tracking, self.orcas, self.accounts, {**MACHINE, "limits": LIMITS},
                         run="run_fleet", clock=self.clock, jobs=self.jobs, log=self.logs.append)
        self.tracking.rows = [row(1, status="In Progress"), row(2, status="In Progress")]
        self.lease(1, age=300)
        self.lease(2, age=60)

    def usage(self, *names):
        reading = UsageReading(time(), (UsageWindow("session", 87, None), UsageWindow("weekly", 10, None)))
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
