import time

from fleet.store import DecisionsStore, LeaseSession, open_project
from fleet.store.accounts import AccountKey, UsageReading

from .support import MACHINE, REPO, LoopCase, row

PROMPT = "Hooks need review: 3 hooks are new or changed"


class BlockedFirstScreenTest(LoopCase):
    def setUp(self):
        super().setUp()
        self.loop.machine = {**MACHINE, "tiers": {**MACHINE["tiers"], "normal": [*MACHINE["tiers"]["normal"], "claude/opus/medium"]},
                             "accounts": {**MACHINE["accounts"], "acct-claude": {"agent": "claude", "hosts": ["mac"]}}}

    def seen(self):
        at = self.clock.now - 30
        readings = {AccountKey("mac", "codex", name): UsageReading(at, ()) for name in ("acct-mac", "acct-mac-2")}
        readings[AccountKey("mac", "claude", "acct-claude")] = UsageReading(at, ())
        self.accounts.record_pass(readings, now=time.time())

    def stuck(self):
        self.tracking.rows = [row(1, status="In Progress")]
        self.seen()
        self.open_lease(age=60)
        self.orcas["mac"].screens["term_old_1"] = [PROMPT, "> 1. Review hooks"]
        self.check()

    def test_a_session_stuck_at_a_startup_prompt_is_failed_held_and_named_for_the_operator(self):
        self.stuck()
        self.clock.now += 11 * 60
        self.seen()

        [record] = self.check()["actions"]

        self.assertEqual(record["kind"], "switch")
        self.assertEqual(self.leases()[0].session.route, "claude/opus/medium")
        self.assertEqual(self.leases()[0].session.account, "acct-claude")
        [account] = [a for a in self.accounts.list_accounts(now=self.clock.now) if a.key.account == "acct-mac"]
        self.assertEqual(account.reason, "blocked at startup prompt")
        [decision] = [d for d in DecisionsStore(self.accounts.path).list_decisions() if d.kind == "blocked"]
        self.assertIn(PROMPT, decision.body)

    def test_a_session_still_inside_the_first_turn_window_is_left_alone(self):
        self.stuck()
        self.clock.now += 60
        self.seen()

        self.check()

        self.assertEqual(self.leases()[0].session.dispatch, "ctx_old_1")

    def test_a_coder_on_a_route_that_reports_no_turns_is_left_alone_with_text_on_screen(self):
        self.tracking.rows = [row(1, status="In Progress")]
        self.seen()
        session = LeaseSession("ctx_old_1", "term_old_1", "mac", "acct-grok", "grok/grok-4.7/xhigh", "normal")
        with open_project(self.project.database, clock=lambda: self.clock.now - 60) as store:
            store.open_lease(1, "coder", repository=REPO, stage="Coding", session=session)
        self.orcas["mac"].screens["term_old_1"] = ["working on the ticket", "> running tests"]
        self.check()
        self.clock.now += 11 * 60
        self.seen()

        self.check()

        self.assertEqual(self.leases()[0].session.dispatch, "ctx_old_1")
        self.assertEqual([d for d in DecisionsStore(self.accounts.path).list_decisions() if d.kind == "blocked"], [])
