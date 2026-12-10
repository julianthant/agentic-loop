import time
from json import dumps
from unittest.mock import patch

from fleet.loop.run import actions
from fleet.orca.adapter import OrcaError
from fleet.store import DecisionsStore, LeaseSession, open_project
from fleet.store.accounts import AccountKey, AccountsStoreError, UsageReading, UsageWindow

from .support import MACHINE, REPO, ROUTE, LoopCase, row
from .test_harness import shown

FULL = (UsageWindow("session", 100, time.time() + 3600),)


class SwitchTest(LoopCase):
    def usage(self, **windows):
        self.accounts.record_pass({AccountKey("mac", "codex", name): UsageReading(time.time(), windows.get(name, ()))
                                   for name in ("acct-mac", "acct-mac-2")}, now=time.time())

    def test_a_lease_on_an_account_at_100_percent_restarts_on_another_in_the_same_worktree(self):
        self.tracking.rows = [row(1, status="In Progress")]
        self.usage(**{"acct-mac": FULL})
        self.open_lease(age=60)
        [record] = self.check()["actions"]
        self.assertEqual((record["kind"], record["account"]), ("switch", "acct-mac"))
        [lease] = self.leases()
        self.assertEqual((lease.session.account, lease.restarts), ("acct-mac-2", 1))
        orca = self.orcas["mac"]
        [start] = [call for name, call in orca.calls if name == "start_worker"]
        self.assertEqual(start["worktree"], orca.worktrees["task/a"])
        self.assertIn(("stop_worker", {"dispatch": "ctx_old_1", "terminal": "term_old_1"}), orca.calls)
        switched = self.accounts.check_state("switch:example-org/example-app#1")["result"]
        self.assertEqual((switched["from"], switched["to"]), ("acct-mac", "acct-mac-2"))
        self.assertIn("100%", switched["reason"])

    def test_a_usage_limit_on_the_screen_moves_a_lease_that_orca_still_shows_free(self):
        self.tracking.rows = [row(1, status="In Progress")]
        self.seen()
        self.open_lease(age=60)
        self.orcas["mac"].screens["term_old_1"] = ["You've hit your usage limit."]
        self.check()
        [lease] = self.leases()
        self.assertEqual(lease.session.account, "acct-mac-2")

    def test_a_completed_turn_below_the_limit_leaves_the_session_on_its_account(self):
        self.tracking.rows = [row(1, status="In Progress")]
        self.seen()
        self.open_lease(age=60)
        self.orcas["mac"].screens["term_old_1"] = [
            "■ You've hit your usage limit.", "› Try again", "• The change is ready.", "  Worked for 12s • 11:02 PM",
        ]

        self.check()

        self.assertIsNone(self.accounts.list_accounts()[0].quota_until)
        self.assertEqual(self.leases()[0].session.dispatch, "ctx_old_1")

    def test_a_second_identical_limit_after_recovery_places_a_new_hold(self):
        self.tracking.rows = [row(1, status="In Progress")]
        self.seen(**{"acct-mac-2": FULL})
        self.open_lease(age=60)
        orca = self.orcas["mac"]
        limit = "■ You've hit your usage limit."
        orca.screens["term_old_1"] = [limit]
        self.check()
        first_hold = self.accounts.list_accounts()[0].quota_until
        self.assertIsNotNone(first_hold)

        self.clock.now += 61
        self.seen()
        orca.harness["ctx_old_1"] = shown(self.clock, output_ago=0)
        orca.screens["term_old_1"] += ["• Working (12s)"]
        self.check()
        self.assertIsNone(self.accounts.list_accounts()[0].quota_until)

        self.clock.now += 61
        orca.harness["ctx_old_1"] = shown(self.clock, output_ago=0)
        orca.screens["term_old_1"] += ["  Worked for 12s • 11:02 PM", limit]
        self.check()
        self.assertGreater(self.accounts.list_accounts()[0].quota_until, first_hold)
        self.assertEqual(self.leases()[0].session.account, "acct-mac-2")

    def test_a_newer_accepted_usage_reading_beats_a_limit_on_the_screen(self):
        self.tracking.rows = [row(1, status="In Progress")]
        self.seen(**{"acct-mac": (UsageWindow("weekly", 1, self.clock.now + 3600),)})
        self.open_lease(age=60)
        orca = self.orcas["mac"]
        orca.screens["term_old_1"] = ["■ You've hit your usage limit."]
        orca.harness["ctx_old_1"] = shown(self.clock, output_ago=45)

        self.check()

        self.assertIsNone(self.accounts.list_accounts()[0].quota_until)
        self.assertEqual(self.leases()[0].session.dispatch, "ctx_old_1")

    def seen(self, **windows):
        at = self.clock.now - 30
        self.accounts.record_pass({AccountKey("mac", "codex", name): UsageReading(at, windows.get(name, ()))
                                   for name in ("acct-mac", "acct-mac-2")}, now=time.time())

    def unreachable_screen(self):
        self.tracking.rows = [row(1, status="In Progress")]
        self.open_lease(age=60)
        self.orcas["mac"].screens["term_old_1"] = [
            "■ stream disconnected before completion: error sending request for url (https://chatgpt.com/)"]

    def test_an_unreachable_provider_on_the_screen_moves_the_lease_and_holds_the_account_as_unreachable(self):
        self.seen()
        self.unreachable_screen()
        [record] = self.check()["actions"]
        self.assertEqual(record["kind"], "switch")
        self.assertEqual(self.leases()[0].session.account, "acct-mac-2")
        held = next(account for account in self.accounts.list_accounts() if account.key.account == "acct-mac")
        self.assertEqual(held.reason, "unreachable")
        self.assertIsNone(held.quota_until)

    def test_an_unchanged_screen_tail_does_not_hold_the_account_again_after_it_recovers(self):
        self.seen(**{"acct-mac-2": FULL})
        self.unreachable_screen()
        [record] = self.check()["actions"]
        self.assertIn("waiting: unreachable", record["state"])
        mac = AccountKey("mac", "codex", "acct-mac")
        self.assertEqual(self.accounts.list_accounts()[0].reason, "unreachable")
        self.accounts.record_pass({mac: UsageReading(self.clock.now + 5, ()),
                                   AccountKey("mac", "codex", "acct-mac-2"): UsageReading(self.clock.now + 5, FULL)},
                                  now=time.time())
        self.clock.now += 61
        self.check()
        self.assertTrue(self.accounts.list_accounts()[0].available, self.accounts.list_accounts()[0].reason)
        self.assertEqual(self.leases()[0].session.dispatch, "ctx_old_1")

    def test_the_same_error_still_visible_under_new_output_does_not_hold_a_recovered_account_again(self):
        self.seen(**{"acct-mac-2": FULL})
        self.unreachable_screen()
        self.check()
        mac = AccountKey("mac", "codex", "acct-mac")
        self.accounts.record_pass({mac: UsageReading(self.clock.now + 5, ()),
                                   AccountKey("mac", "codex", "acct-mac-2"): UsageReading(self.clock.now + 5, ())},
                                  now=time.time())
        self.orcas["mac"].screens["term_old_1"] = [*self.orcas["mac"].screens["term_old_1"], "• Working (12s)"]
        self.clock.now += 61
        self.check()
        self.assertTrue(self.accounts.list_accounts()[0].available, self.accounts.list_accounts()[0].reason)
        self.assertEqual(self.leases()[0].session.dispatch, "ctx_old_1")

    def test_an_outage_whose_hold_failed_to_commit_is_taken_on_the_retry(self):
        self.seen()
        self.unreachable_screen()
        failing = patch("fleet.store.accounts._hold_unreachable", side_effect=AccountsStoreError("locked"))
        with failing, self.assertRaises(AccountsStoreError):
            self.check()
        self.assertNotEqual(self.accounts.list_accounts()[0].reason, "unreachable")
        self.seen()
        self.clock.now += 61
        [record] = self.check()["actions"]
        self.assertEqual(record["kind"], "switch")
        self.assertEqual(self.leases()[0].session.account, "acct-mac-2")

    def test_sign_in_or_billing_refusals_switch_a_new_coder_and_hold_the_seat(self):
        self.tracking.rows = [row(1, status="In Progress")]
        self.usage()
        self.open_lease(age=60)
        orca = self.orcas["mac"]
        orca.screens["term_old_1"] = ["API Error: Payment past due. Update your payment method."]
        when = self.clock.now = time.time() + 1
        [record] = self.check()["actions"]
        self.assertEqual(record["kind"], "switch")
        self.assertEqual(record["state"], "queued")
        self.assertIn("sign-in required", self.switch_states()[0])
        self.assertEqual(self.leases()[0].session.account, "acct-mac-2")

        key = AccountKey("mac", "codex", "acct-mac")
        alternate = AccountKey("mac", "codex", "acct-mac-2")
        self.accounts.record_pass({key: None, alternate: UsageReading(when + 1, ())}, now=when + 1)
        self.assertEqual(self.accounts.list_accounts(now=when + 1)[0].reason, "sign-in required")
        self.accounts.record_pass({key: UsageReading(when, ()), alternate: UsageReading(when + 1, ())}, now=when + 1)
        self.assertEqual(self.accounts.list_accounts(now=when + 1)[0].reason, "sign-in required")
        self.accounts.record_pass({key: UsageReading(when + 2, ()), alternate: UsageReading(when + 1, ())}, now=when + 2)
        self.assertTrue(self.accounts.list_accounts(now=when + 2)[0].available)

    def open_claude_lease(self):
        self.tracking.rows = [row(1, status="In Progress")]
        key = AccountKey("mac", "claude", "acct-claude")
        self.loop.machine = MACHINE | {"accounts": MACHINE["accounts"] | {
            key.account: {"agent": key.agent, "hosts": [key.host]},
        }}
        self.accounts.record_pass({key: UsageReading(self.clock.now, ())}, now=self.clock.now)
        session = LeaseSession("ctx_claude", "term_claude", key.host, key.account, "claude/opus/medium", "hard")
        with open_project(self.project.database, clock=self.clock) as store:
            store.open_lease(1, "coder", repository=REPO, stage="Coding", session=session)
        return key, session

    def test_claude_login_prompt_on_its_own_screen_holds_its_account(self):
        key, session = self.open_claude_lease()
        self.orcas["mac"].screens[session.terminal] = ["Please run /login"]
        self.clock.now += 1

        [record] = self.check()["actions"]

        self.assertEqual(record["kind"], "switch")
        [account] = [account for account in self.accounts.list_accounts(now=self.clock.now) if account.key == key]
        self.assertEqual(account.reason, "sign-in required")

    def test_a_session_stuck_at_a_startup_prompt_is_failed_held_and_named_for_the_operator(self):
        self.tracking.rows = [row(1, status="In Progress")]
        self.seen()
        self.open_lease(age=60)
        prompt = "Hooks need review: 3 hooks are new or changed"
        self.orcas["mac"].screens["term_old_1"] = [prompt, "> 1. Review hooks"]
        self.check()
        self.clock.now += 11 * 60
        self.seen()

        [record] = self.check()["actions"]

        self.assertEqual(record["kind"], "switch")
        self.assertEqual(self.leases()[0].session.account, "acct-mac-2")
        [account] = [a for a in self.accounts.list_accounts(now=self.clock.now) if a.key.account == "acct-mac"]
        self.assertEqual(account.reason, "blocked at startup prompt")
        [decision] = [d for d in DecisionsStore(self.accounts.path).list_decisions() if d.kind == "blocked"]
        self.assertIn(prompt, decision.body)

    def test_a_session_still_inside_the_first_turn_window_is_left_alone(self):
        self.tracking.rows = [row(1, status="In Progress")]
        self.seen()
        self.open_lease(age=60)
        self.orcas["mac"].screens["term_old_1"] = ["Hooks need review: 3 hooks are new or changed"]
        self.check()
        self.clock.now += 60
        self.seen()

        self.check()

        self.assertEqual(self.leases()[0].session.dispatch, "ctx_old_1")

    def test_escalation_quoting_a_codex_start_error_leaves_the_claude_sender_available(self):
        key, session = self.open_claude_lease()
        self.orcas["mac"].inbox = [{
            "id": "review-start", "type": "escalation", "subject": "Could not start the Codex reviewer",
            "body": "The Codex reviewer reported `account/read failed: workspace routing discovery timed out`.",
            "payload": dumps({"dispatchId": session.dispatch}),
        }]

        self.check()
        self.check()

        [account] = [account for account in self.accounts.list_accounts(now=self.clock.now) if account.key == key]
        self.assertTrue(account.available, account.reason)
        self.assertEqual(self.leases()[0].session, session)

    def test_legacy_mail_marker_does_not_hold_the_account(self):
        key, session = self.open_claude_lease()
        self.accounts.record_check(f"sign_in:{session.dispatch}", {"checked_at": self.clock.now})

        self.check()

        [account] = [account for account in self.accounts.list_accounts(now=self.clock.now) if account.key == key]
        self.assertTrue(account.available, account.reason)
        self.assertEqual(self.leases()[0].session, session)

    def test_a_definite_sign_in_refusal_retries_the_claim_on_another_account(self):
        self.usage()
        orca = self.orcas["mac"]
        start = orca.start_worker

        def signed_out(**fields):
            orca.start_worker = start
            orca.calls.append(("start_worker", fields))
            error = OrcaError("orchestration worker-start failed (exit 1): sign_in_required: log in", "sign_in_required")
            error.refused = True
            raise error

        orca.start_worker = signed_out
        self.check()
        self.assertEqual(self.leases(), [])
        self.assertIsNone(self.tracking.rows[0]["card"]["agent"])
        self.clock.now += 61
        self.check()
        self.assertEqual(self.leases()[0].session.account, "acct-mac-2")
        self.assertEqual([fields["account"] for name, fields in orca.calls if name == "start_worker"],
                         ["acct-mac", "acct-mac-2"])

    def test_a_rate_limited_lease_takes_the_one_free_seat_before_a_new_ticket(self):
        self.tracking.rows = [row(1, status="In Progress"), row(2)]
        self.loop.machine = MACHINE | {"limits": {"acct-mac-2": {"sessions": 1}}}
        self.usage(**{"acct-mac": FULL})
        self.open_lease(age=60)
        records = {record["issue"]: record for record in self.check()["actions"]}
        self.assertEqual(records[1]["kind"], "switch")
        self.assertTrue(records[2]["state"].startswith("waiting"), records[2])
        self.assertEqual([lease.issue for lease in self.leases()], [1])

    def test_a_merging_lease_waits_while_its_pull_request_is_mid_merge(self):
        self.tracking.rows = [row(1, status="In Progress")]
        self.usage(**{"acct-mac": FULL})
        self.open_lease(age=60)
        with patch("fleet.loop.run.actions.pr_mid_merge", return_value=True):
            with open_project(self.project.database) as store:
                store.set_stage(1, "coder", "Merging", None)
            self.check()
            [record] = [record for record in self.check()["actions"] if record["state"] != "queued"]
        self.assertEqual(record["state"], "waiting: mid-merge")
        self.assertEqual(self.leases()[0].session.account, "acct-mac")

    def limited_lease(self):
        self.tracking.rows = [row(1, status="In Progress")]
        self.usage(**{"acct-mac": FULL})
        self.open_lease(age=60)
        return self.orcas["mac"]

    def switch_states(self):
        self.clock.now += 61
        return [record["state"] for record in self.check()["actions"]
                if record["kind"] == "switch" and record["state"] != "queued"]

    def test_a_failure_after_the_lease_moved_still_reports_started_and_names_the_failure_apart(self):
        for target, recorded in (("fleet.loop.run.actions.record_switch", False),
                                 ("fleet.loop.run.restart.record_session_base", True)):
            with self.subTest(target=target):
                self.setUp()
                self.limited_lease()
                with patch(target, side_effect=OSError("disk full")):
                    self.check()
                    records = {record["kind"]: record["state"] for record in self.loop.check()["actions"]}
                self.assertTrue(records["switch"].startswith("started: "), records)
                self.assertEqual(records["switch cleanup"], "failed: OSError: disk full")
                self.assertEqual(self.leases()[0].session.account, "acct-mac-2")
                self.assertEqual(self.accounts.check_state(f"switch:{REPO}#1")["result"] is not None, recorded)

    def test_an_answer_that_arrives_after_the_check_snapshot_still_holds_the_coder(self):
        orca = self.limited_lease()
        reason = actions.switch_reason

        def answered(*args, **kwargs):
            with open_project(self.project.database) as store:
                store.hold_answer("msg_q", "ctx_old_1", "Yes, merge it.")
            return reason(*args, **kwargs)

        with patch("fleet.loop.run.actions.switch_reason", answered):
            self.check()
        [record] = [record for record in self.jobs.take_results() if record["kind"] == "switch"]
        self.assertEqual(record["state"], "failed: operator question is pending")
        self.assertEqual([name for name, _ in orca.calls if name == "start_worker"], [])
        self.assertEqual(self.leases()[0].session.dispatch, "ctx_old_1")

    def test_a_switch_that_cannot_confirm_mail_reports_failed_retries_and_escalates(self):
        orca = self.limited_lease()
        read_mail = orca.read_mail

        def unreadable(**fields):
            raise OrcaError("orchestration check failed (exit 1): request_mismatch", "request_mismatch")

        orca.read_mail = unreadable
        with patch.dict("fleet.loop.run.questions._SKIPS", clear=True):
            self.switch_states()
            states = [state for _ in range(3) for state in self.switch_states()]
            self.assertFalse([state for state in states if state.startswith("started")], states)
            self.assertEqual(states.count("failed: inbox read could not be confirmed"), 3, states)
            self.assertEqual(self.leases()[0].session.dispatch, "ctx_old_1")
            [stuck] = [d for d in DecisionsStore(self.accounts.path).list_decisions() if d.kind == "stuck"]
            self.assertIn("inbox read could not be confirmed", stuck.subject)

            orca.read_mail = read_mail
            self.switch_states()
        self.assertEqual(self.leases()[0].session.account, "acct-mac-2")

    def test_a_launch_that_fails_mid_interval_is_retried_by_every_next_check_and_recorded_only_once_moved(self):
        orca = self.limited_lease()
        start = orca.start_worker
        progress = self.dir / "roadmap" / "tickets" / "1" / "progress.md"
        progress.parent.mkdir(parents=True)
        progress.write_text("# progress\n", encoding="utf-8")
        switch = f"switch:{REPO}#1"
        launches = []

        def refused(**fields):
            launches.append(fields["account"])
            self.clock.now += 20
            error = OrcaError("worker-start returned no session")
            error.refused = True
            raise error

        orca.start_worker = refused
        self.assertEqual(self.switch_states(), [])
        for attempts in (2, 3):
            self.assertEqual(self.switch_states(), ["failed: OrcaError: worker-start returned no session"])
            self.assertEqual(len(launches), attempts)
        self.assertEqual(self.leases()[0].session.dispatch, "ctx_old_1")
        self.assertEqual(progress.read_text(encoding="utf-8"), "# progress\n")
        self.assertIsNone(self.accounts.check_state(switch)["result"])

        orca.start_worker = start
        self.assertEqual(self.switch_states(), ["failed: OrcaError: worker-start returned no session"])
        self.assertEqual(len(launches), 3)
        self.assertEqual(self.leases()[0].session.account, "acct-mac-2")
        self.assertEqual(progress.read_text(encoding="utf-8").count("Account switch: acct-mac -> acct-mac-2"), 1)
        self.assertEqual(self.accounts.check_state(switch)["result"]["to"], "acct-mac-2")


class JustInTimeTest(LoopCase):
    def test_every_check_reads_usage_once_and_picks_from_that_reading(self):
        def orca_shows_it_full():
            self.reads += 1
            self.accounts.record_pass({AccountKey("mac", "codex", "acct-mac"): UsageReading(time.time(), FULL)},
                                      now=time.time())

        self.loop.read_usage = orca_shows_it_full
        [start] = self.check()["actions"]
        self.assertEqual(self.reads, 1)
        self.assertIn("quota exhausted", start["state"])
        self.assertEqual(self.leases(), [])

    def test_an_account_whose_reading_is_old_is_unavailable_and_names_its_age(self):
        self.clock.now += 40 * 60
        [start] = self.check()["actions"]
        self.assertIn("usage read failing: 40m", start["state"])
        self.assertIn(ROUTE, start["state"])
