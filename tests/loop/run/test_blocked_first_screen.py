import time
from dataclasses import replace
from os import environ
from unittest.mock import patch

from fleet.loop.run.harness import first_turn_seconds, switch_reason
from fleet.store import DecisionsStore, LeaseSession, open_project
from fleet.store.accounts import BLOCKED_AT_PROMPT, AccountKey, UsageReading

from .support import MACHINE, REPO, ROUTE, LoopCase, row

PROMPT = "Hooks need review: 3 hooks are new or changed"
CODEX_SCREEN = (
    "Hooks need review",
    "3 hooks are new or changed.",
    "Hooks can run outside the sandbox after you trust them.",
    "› 1. Review hooks",
    "2. Trust all and continue",
    "3. Continue without trusting (hooks won't run)",
)
CLAUDE_SCREEN = (
    "│ Quick safety check: Is this a project you created or one you trust? (Like │",
    "│ your own code, a well-known open source project, or work from your team). │",
    "│ If not, take a moment to review what's in this folder first. │",
    "│ Claude Code'll be able to read, edit, and execute files here. │",
    "│ Security guide │",
    "│ ❯ 1. Yes, I trust this folder and its repository │",
    "│   2. No, exit Claude Code │",
)


class StuckCase(LoopCase):
    seated = (("mac", "codex", "acct-mac"), ("mac", "codex", "acct-mac-2"))

    def seen(self):
        at = self.clock.now - 30
        self.accounts.record_pass({AccountKey(*key): UsageReading(at, ()) for key in self.seated}, now=time.time())

    def stuck(self, screen=CODEX_SCREEN, account="acct-mac", route=ROUTE):
        self.tracking.rows = [row(1, status="In Progress")]
        self.seen()
        session = LeaseSession("ctx_old_1", "term_old_1", "mac", account, route, "normal")
        with open_project(self.project.database, clock=lambda: self.clock.now - 60) as store:
            store.open_lease(1, "coder", repository=REPO, stage="Coding", session=session)
        self.orcas["mac"].lease_terminals = {session.dispatch: session.terminal}
        self.orcas["mac"].screens[session.terminal] = list(screen)
        self.check()

    def blocked(self):
        return [d for d in DecisionsStore(self.accounts.path).list_decisions() if d.kind == "blocked"]

    def free_claude(self, host="mac"):
        machine = self.loop.machine
        self.loop.machine = {
            **machine,
            "tiers": {**machine["tiers"], "normal": [*machine["tiers"]["normal"], "claude/opus/medium"]},
            "accounts": {**machine["accounts"], "acct-claude": {"agent": "claude", "hosts": [host]}},
        }
        self.seated = (*self.seated, (host, "claude", "acct-claude"))
        self.seen()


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
            "[y/n]",
            "Enter to confirm",
            "please answer [y/n]",
            'the note quotes "enter to confirm"',
            *CODEX_SCREEN,
            "Press enter to confirm or esc to go back",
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
        self.assertEqual(decision.body.split("shows:\n", 1)[1].split("\nDismiss it", 1)[0], "\n".join(CODEX_SCREEN))
        self.assertEqual([name for name, _ in self.orcas["mac"].calls if name in ("send_text", "interrupt")], [])

    def test_a_folder_trust_prompt_holds_only_its_own_lines(self):
        self.stuck(screen=(
            "Accessing workspace:",
            "/work",
            "Enter to confirm",
            *CLAUDE_SCREEN,
        ), account="acct-claude", route="claude/opus/medium")
        self.clock.now += 11 * 60
        self.seen()

        self.check()

        [decision] = self.blocked()
        quoted = decision.body.split("shows:\n", 1)[1].split("\nDismiss it", 1)[0]
        self.assertEqual(quoted, "\n".join((
            "Quick safety check: Is this a project you created or one you trust? (Like",
            "your own code, a well-known open source project, or work from your team).",
            "If not, take a moment to review what's in this folder first.",
            "Claude Code'll be able to read, edit, and execute files here.",
            "Security guide",
            "❯ 1. Yes, I trust this folder and its repository",
            "2. No, exit Claude Code",
        )))
        self.assertNotIn("/work", decision.body)
        self.assertNotIn("Enter to confirm", decision.body)
        self.assertEqual([name for name, _ in self.orcas["mac"].calls if name in ("send_text", "interrupt")], [])

    def test_an_echoed_brief_that_mentions_the_prompt_is_not_a_hold(self):
        self._not_a_prompt(('The echoed brief mentions Hooks need review before editing.',))

    def test_a_message_containing_a_yes_no_marker_is_not_a_hold(self):
        self._not_a_prompt(("operator message: choose [y/n] now",))

    def test_quoted_enter_to_confirm_is_not_a_hold(self):
        self._not_a_prompt(('the note quotes "enter to confirm" and continues',))

    def test_standalone_prompt_examples_in_an_echoed_brief_are_not_a_hold(self):
        self._not_a_prompt(("Examples for the review:", *CODEX_SCREEN[:2], "[y/n]", "Enter to confirm", PROMPT))

    def test_a_codex_prompt_on_a_claude_route_is_not_a_hold(self):
        self._not_a_prompt(CODEX_SCREEN, account="acct-claude", route="claude/opus/medium")

    def test_a_claude_prompt_on_a_codex_route_is_not_a_hold(self):
        self._not_a_prompt(CLAUDE_SCREEN)

    def test_a_dialog_in_the_scrollback_above_the_working_prompt_is_not_a_hold(self):
        self._not_a_prompt((*CODEX_SCREEN, "› Write tests for this change"))

    def test_the_codex_runtime_hook_status_is_not_a_hold(self):
        self._not_a_prompt(("3 hooks need review before they can run.",))

    def _reason(self, account, now):
        [row] = [item for item in self.accounts.list_accounts(now=now) if item.key.account == account]
        return row.reason

    def _not_a_prompt(self, screen, account="acct-mac", route=ROUTE):
        self.stuck(screen=screen, account=account, route=route)
        self.clock.now += 11 * 60
        self.seen()

        self.check()

        self.assertEqual(self.leases()[0].session.dispatch, "ctx_old_1")
        self.assertEqual(self.blocked(), [])
        self.assertNotEqual(self._reason(account, self.clock.now), BLOCKED_AT_PROMPT)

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
        self.orcas["mac"].screens["term_old_1"] = list(CODEX_SCREEN)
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

        stopped = self.startup_reason(lease, recheck=lambda current: arrived)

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
        self.assertEqual(self.startup_reason(lease), BLOCKED_AT_PROMPT)
        until = self.accounts.check_state(kind)["result"]["until"]
        self.clock.now += 5 * 60

        self.assertEqual(self.startup_reason(lease), BLOCKED_AT_PROMPT)

        self.assertEqual(self.accounts.check_state(kind)["result"]["until"], until)
        self.assertEqual(len(self.blocked()), 1)

    def test_each_interrupted_write_can_resume_with_the_original_expiry_and_prompt(self):
        self.stuck()
        self.clock.now += 11 * 60
        self.seen()
        lease = self.leases()[0]
        at = self.clock.now

        def interrupt_after(write):
            def write_and_interrupt(*args, **kwargs):
                write(*args, **kwargs)
                raise RuntimeError("interrupted")
            return write_and_interrupt

        for owner, name in ((self.accounts, "record_check"), (self.accounts, "record_blocked_hold"),
                            (DecisionsStore, "add"), (self.accounts, "record_check")):
            with self.subTest(write=name), patch.object(owner, name, interrupt_after(getattr(owner, name))):
                with self.assertRaisesRegex(RuntimeError, "interrupted"):
                    self.startup_reason(lease)
            self.orcas["mac"].screens[lease.session.terminal] = []
            self.clock.now += 60

        self.assertEqual(self.startup_reason(lease), BLOCKED_AT_PROMPT)
        self.assertEqual(self._reason("acct-mac", at + 12 * 60 * 60 - 1), BLOCKED_AT_PROMPT)
        self.assertNotEqual(self._reason("acct-mac", at + 12 * 60 * 60), BLOCKED_AT_PROMPT)
        [decision] = self.blocked()
        self.assertEqual(decision.received_at, at)
        self.assertIn("\n".join(CODEX_SCREEN), decision.body)

    def test_a_hold_that_cannot_be_written_is_not_claimed(self):
        self.stuck(account="acct-ghost")
        self.clock.now += 11 * 60
        self.seen()
        lease = self.leases()[0]

        stopped = self.startup_reason(lease)

        self.assertIsNone(stopped)
        self.assertEqual(self.blocked(), [])

    def test_an_unwritten_startup_hold_does_not_hide_an_account_limit(self):
        self.stuck(account="acct-ghost")
        self.clock.now += 11 * 60
        self.seen()
        lease = self.leases()[0]
        key = AccountKey("mac", "codex", "acct-ghost")
        at = self.clock.now
        self.assertIsNone(self.startup_reason(lease))

        [account] = [entry for entry in self.accounts.list_accounts(now=at) if entry.key.account == "acct-mac"]
        snapshot = replace(account, key=key, quota_until=at + 3600)
        self.assertEqual(switch_reason(self.orcas["mac"], self.accounts, lease, snapshot, at,
                                       dead=False, recheck=lambda current: current, clock=self.clock), "quota hold")
        self.assertEqual(self.blocked(), [])

        self.clock.now += 60
        self.orcas["mac"].screens[lease.session.terminal] = []
        self.seated = (*self.seated, (key.host, key.agent, key.account))
        self.seen()

        self.assertEqual(self.startup_reason(lease), BLOCKED_AT_PROMPT)
        [decision] = self.blocked()
        self.assertEqual(decision.received_at, at)
        self.assertEqual(self._reason("acct-ghost", at + 12 * 60 * 60 - 1), BLOCKED_AT_PROMPT)
        self.assertNotEqual(self._reason("acct-ghost", at + 12 * 60 * 60), BLOCKED_AT_PROMPT)

    def startup_reason(self, lease, recheck=lambda current: current):
        return switch_reason(self.orcas["mac"], self.accounts, lease, None, self.clock.now,
                             dead=False, recheck=recheck, clock=self.clock)


class NoOtherRouteTest(StuckCase):
    hosts = ("mac", "pc")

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

    def test_a_waiting_launch_keeps_its_startup_recovery_after_a_quota_hold(self):
        self.stuck()
        self.persist_coding_round()
        self.clock.now += 11 * 60
        self.seen()
        self.check()
        self.assertEqual(self.leases()[0].session.dispatch, "ctx_old_1")

        self.clock.now += 60
        incumbent = AccountKey("mac", "codex", "acct-mac")
        self.assertTrue(self.accounts.record_quota_hold(incumbent, now=self.clock.now,
                                                        resets_at=self.clock.now + 3600))

        [waiting] = [action for action in self.check()["actions"] if action["kind"] == "switch"]

        self.assertTrue(waiting["state"].startswith(f"waiting: {BLOCKED_AT_PROMPT}"))
        self.assertEqual(self.leases()[0].session.dispatch, "ctx_old_1")
        self.assertEqual(self.round_row().state, "coding")
        self.free_claude("pc")

        self.check()

        [lease] = self.leases()
        self.assertEqual((lease.session.host, lease.session.route, lease.session.account),
                         ("pc", "claude/opus/medium", "acct-claude"))
        self.assertNotEqual(lease.session.dispatch, "ctx_old_1")
        self.assertEqual(self.round_row().state, "coding")
        self.assertEqual(len(self.blocked()), 1)

    def persist_coding_round(self):
        self.orcas["mac"].worktrees["task/a"] = "/worktree"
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


class OtherHostTest(StuckCase):
    hosts = ("mac", "pc")
    seated = StuckCase.seated + (("pc", "codex", "acct-pc"),)

    def test_a_blocked_launch_moves_to_a_supported_route_on_another_project_host(self):
        self.stuck()
        self.clock.now += 11 * 60
        self.seen()

        [waiting] = [action for action in self.check()["actions"] if action["kind"] == "switch"]

        self.assertTrue(waiting["state"].startswith(f"waiting: {BLOCKED_AT_PROMPT}"))
        self.assertEqual(self.leases()[0].session.dispatch, "ctx_old_1")
        self.free_claude("pc")

        self.check()

        [lease] = self.leases()
        self.assertEqual((lease.session.host, lease.session.account, lease.session.route),
                         ("pc", "acct-claude", "claude/opus/medium"))
