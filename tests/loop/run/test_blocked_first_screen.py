import time
from dataclasses import replace
from os import environ
from unittest.mock import patch

from fleet.loop.run.harness import first_screen_stop, first_turn_seconds, switch_reason
from fleet.store import DecisionsStore, LeaseSession, open_project
from fleet.store.accounts import BLOCKED_AT_PROMPT, AccountKey, UsageReading

from .support import MACHINE, REPO, ROUTE, LoopCase, row

PROMPT = "Hooks need review: 3 hooks are new or changed"


class StuckCase(LoopCase):
    seated = (("mac", "codex", "acct-mac"), ("mac", "codex", "acct-mac-2"))

    def seen(self):
        at = self.clock.now - 30
        self.accounts.record_pass({AccountKey(*key): UsageReading(at, ()) for key in self.seated}, now=time.time())

    def stuck(self, screen=(PROMPT, "> 1. Review hooks"), account=None):
        self.tracking.rows = [row(1, status="In Progress")]
        self.seen()
        self.open_lease(age=60, account=account)
        self.orcas["mac"].screens["term_old_1"] = list(screen)
        self.check()

    def blocked(self):
        return [d for d in DecisionsStore(self.accounts.path).list_decisions() if d.kind == "blocked"]


class BlockedFirstScreenTest(StuckCase):
    seated = StuckCase.seated + (("mac", "claude", "acct-claude"),)

    def setUp(self):
        super().setUp()
        self.loop.machine = {**MACHINE, "tiers": {**MACHINE["tiers"], "normal": [*MACHINE["tiers"]["normal"], "claude/opus/medium"]},
                             "accounts": {**MACHINE["accounts"], "acct-claude": {"agent": "claude", "hosts": ["mac"]}}}

    def test_a_session_stuck_at_a_startup_prompt_is_failed_held_and_named_for_the_operator(self):
        self.stuck(screen=(
            'The brief mentions "Hooks need review" in passing.',
            PROMPT,
            "> 1. Review hooks",
            "please answer [y/n]",
            'the note quotes "enter to confirm"',
        ))
        self.clock.now += 11 * 60
        self.seen()
        observed = self.clock.now

        [record] = self.check()["actions"]

        self.assertEqual(record["kind"], "switch")
        self.assertEqual(self.leases()[0].session.route, "claude/opus/medium")
        self.assertEqual(self.leases()[0].session.account, "acct-claude")
        self.assertEqual(self._reason("acct-mac", observed + 12 * 60 * 60 - 1), BLOCKED_AT_PROMPT)
        self.assertNotEqual(self._reason("acct-mac", observed + 12 * 60 * 60), BLOCKED_AT_PROMPT)
        [decision] = self.blocked()
        self.assertEqual(decision.body.split("shows:\n", 1)[1].split("\nDismiss it", 1)[0], PROMPT)
        self.assertEqual([name for name, _ in self.orcas["mac"].calls if name in ("send_text", "interrupt")], [])

    def test_a_folder_trust_prompt_holds_only_its_own_lines(self):
        self.stuck(screen=(
            "Accessing workspace:",
            "/work",
            "Quick safety check: Is this a project you created or one you trust?",
            "Claude Code'll be able to read, edit, and execute files here.",
            "> 1. Yes, I trust this folder",
            "2. No, exit",
            "Enter to confirm   Esc to cancel",
        ))
        self.clock.now += 11 * 60
        self.seen()

        self.check()

        [decision] = self.blocked()
        quoted = decision.body.split("shows:\n", 1)[1].split("\nDismiss it", 1)[0]
        self.assertEqual(quoted, "\n".join((
            "Quick safety check: Is this a project you created or one you trust?",
            "> 1. Yes, I trust this folder",
            "Enter to confirm   Esc to cancel",
        )))
        self.assertNotIn("read, edit, and execute", decision.body)
        self.assertEqual([name for name, _ in self.orcas["mac"].calls if name in ("send_text", "interrupt")], [])

    def test_an_echoed_brief_that_mentions_the_prompt_is_not_a_hold(self):
        self._not_a_prompt(('The echoed brief mentions Hooks need review before editing.',))

    def test_a_message_containing_a_yes_no_marker_is_not_a_hold(self):
        self._not_a_prompt(("operator message: choose [y/n] now",))

    def test_quoted_enter_to_confirm_is_not_a_hold(self):
        self._not_a_prompt(('the note quotes "enter to confirm" and continues',))

    def _reason(self, account, now):
        [row] = [item for item in self.accounts.list_accounts(now=now) if item.key.account == account]
        return row.reason

    def _not_a_prompt(self, screen):
        self.stuck(screen=screen)
        self.clock.now += 11 * 60
        self.seen()

        self.check()

        self.assertEqual(self.leases()[0].session.dispatch, "ctx_old_1")
        self.assertEqual(self.blocked(), [])
        self.assertNotEqual(self._reason("acct-mac", self.clock.now), BLOCKED_AT_PROMPT)

    def test_a_session_still_inside_the_first_turn_window_is_left_alone(self):
        self.stuck()
        self.clock.now += 60
        self.seen()

        self.check()

        self.assertEqual(self.leases()[0].session.dispatch, "ctx_old_1")

    def test_a_banner_only_screen_is_not_a_startup_prompt(self):
        self.stuck(screen=("OpenAI Codex v0.1", "model: gpt-sol"))
        self.clock.now += 11 * 60
        self.seen()

        self.check()

        self.assertEqual(self.leases()[0].session.dispatch, "ctx_old_1")
        self.assertEqual(self.blocked(), [])

    def test_a_coder_on_a_route_that_reports_no_turns_is_left_alone_with_text_on_screen(self):
        self.tracking.rows = [row(1, status="In Progress")]
        self.seen()
        session = LeaseSession("ctx_old_1", "term_old_1", "mac", "acct-grok", "grok/grok-4.7/xhigh", "normal")
        with open_project(self.project.database, clock=lambda: self.clock.now - 60) as store:
            store.open_lease(1, "coder", repository=REPO, stage="Coding", session=session)
        self.orcas["mac"].screens["term_old_1"] = [PROMPT]
        self.check()
        self.clock.now += 11 * 60
        self.seen()

        self.check()

        self.assertEqual(self.leases()[0].session.dispatch, "ctx_old_1")
        self.assertEqual(self.blocked(), [])

    def test_a_first_turn_arriving_during_the_check_cancels_the_hold(self):
        self.stuck()
        self.clock.now += 11 * 60
        self.seen()
        lease = self.leases()[0]
        arrived = replace(lease, harness={"turn": {"at": self.clock.now, "phase": "generating", "tools": {}}})

        stopped = first_screen_stop(self.orcas["mac"], lease, self.accounts, self.clock, lambda current: arrived)

        self.assertIsNone(stopped)
        self.assertEqual(self.blocked(), [])

    def test_the_deadline_is_judged_after_the_heartbeat_goes_stale(self):
        with patch.dict(environ, {"FLEET_FIRST_TURN_SECONDS": "1200"}):
            self.stuck()
            self.clock.now += 21 * 60
            self.seen()
            lease = self.leases()[0]

            reason = switch_reason(self.orcas["mac"], self.accounts, lease, None, self.clock.now, dead=True,
                                   terminated=False, recheck=lambda current: current, clock=self.clock)

        self.assertEqual(reason, BLOCKED_AT_PROMPT)

    def test_a_malformed_timeout_falls_back_to_the_default(self):
        with patch.dict(environ, {"FLEET_FIRST_TURN_SECONDS": "ten minutes"}):
            self.assertEqual(first_turn_seconds(), 600)

    def test_a_retry_keeps_the_original_hold_and_adds_no_second_decision(self):
        self.stuck()
        self.clock.now += 11 * 60
        self.seen()
        lease = self.leases()[0]
        kind = f"first_turn:{lease.session.dispatch}"
        args = (self.orcas["mac"], lease, self.accounts, self.clock, lambda current: current)
        self.assertEqual(first_screen_stop(*args), BLOCKED_AT_PROMPT)
        until = self.accounts.check_state(kind)["result"]["until"]
        self.clock.now += 5 * 60

        self.assertEqual(first_screen_stop(*args), BLOCKED_AT_PROMPT)

        self.assertEqual(self.accounts.check_state(kind)["result"]["until"], until)
        self.assertEqual(len(self.blocked()), 1)

    def test_a_hold_that_cannot_be_written_is_not_claimed(self):
        self.stuck(account="acct-ghost")
        self.clock.now += 11 * 60
        self.seen()
        lease = self.leases()[0]

        stopped = first_screen_stop(self.orcas["mac"], lease, self.accounts, self.clock, lambda current: current)

        self.assertIsNone(stopped)
        self.assertEqual(self.blocked(), [])


class NoOtherRouteTest(StuckCase):
    def test_a_blocked_launch_with_no_free_seat_starts_when_one_frees(self):
        self.stuck()
        self.persist_coding_round()
        self.clock.now += 11 * 60
        self.seen()

        [waiting] = [action for action in self.check()["actions"] if action["kind"] == "switch"]

        self.assertTrue(waiting["state"].startswith("waiting:"))
        self.assertEqual(self.leases()[0].session.dispatch, "ctx_old_1")
        self.assertEqual(self.round_row().state, "coding")
        self.free_claude()

        self.check()

        [lease] = self.leases()
        self.assertEqual((lease.session.route, lease.session.account), ("claude/opus/medium", "acct-claude"))
        self.assertNotEqual(lease.session.dispatch, "ctx_old_1")
        self.assertEqual(self.round_row().state, "coding")

    def persist_coding_round(self):
        with open_project(self.project.database) as store, store._transaction(immediate=True):
            store._connection.execute(
                """INSERT INTO tickets (
                       repository, issue, state, head_sha, branch, worktree, ci_rounds, tier, updated_at,
                       host, dispatch, terminal, fix_rounds, coder_route, resume_rounds)
                   VALUES (?, 1, 'coding', ?, 'task/a', '/worktree', 0, 'normal', ?, 'mac',
                           'ctx_old_1', 'term_old_1', 0, ?, 0)""",
                (REPO, "a" * 40, self.clock.now, ROUTE),
            )

    def round_row(self):
        with open_project(self.project.database) as store:
            return store.ticket_round(REPO, 1)

    def free_claude(self):
        machine = self.loop.machine
        self.loop.machine = {
            **machine,
            "tiers": {**machine["tiers"], "normal": [*machine["tiers"]["normal"], "claude/opus/medium"]},
            "accounts": {**machine["accounts"], "acct-claude": {"agent": "claude", "hosts": ["mac"]}},
        }
        self.seated = (*self.seated, ("mac", "claude", "acct-claude"))
        self.seen()


class OtherHostTest(StuckCase):
    hosts = ("mac", "pc")
    seated = StuckCase.seated + (("pc", "codex", "acct-pc"),)

    def test_a_blocked_launch_moves_to_a_supported_route_on_another_project_host(self):
        self.stuck()
        self.clock.now += 11 * 60
        self.seen()

        self.check()

        [lease] = self.leases()
        self.assertEqual((lease.session.host, lease.session.account), ("pc", "acct-pc"))
