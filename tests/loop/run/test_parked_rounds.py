import os
from dataclasses import replace
from threading import Event
from unittest.mock import patch

from fleet.cli.track import api
from fleet.loop.run.inputs import TrackingError
from fleet.orca import OrcaError
from fleet.store import open_project
from fleet.store.accounts import AccountKey, UsageReading, UsageWindow
from fleet.store.tickets import TicketRounds

from .support import REPO, row
from .test_rounds import FAILURE, SHA, RoundCase, run


class BlockedRoundsTest(RoundCase):
    def test_resumes_from_handoff_once_every_named_blocker_is_closed(self):
        reason = "Waiting on: issue:2, ticket:other/project#3"
        self.progress.write_text("Continue the unfinished change.\n", encoding="utf-8")
        self.assertEqual(self.invoke("--blocked", reason)[0], 0)
        local = row(2, status="In Progress")
        self.tracking.rows.append(local)
        other = row(3, status="In Progress")
        fresh_issue = self.tracking.fresh_issue

        def lookup(repo, number):
            if (repo, number) == ("other/project", 3):
                return other
            return fresh_issue(repo, number)

        with patch.object(self.tracking, "fresh_issue", side_effect=lookup):
            for _ in range(3):
                result = self.check()
            self.assertEqual(result["decisions"], [])
            self.assertEqual(self.starts(), [])
            other["state"] = "closed"
            for _ in range(3):
                result = self.check()
            self.assertEqual(result["decisions"], [])
            self.assertEqual(self.starts(), [])
            local["state"] = "closed"
            for _ in range(4):
                result = self.check()
        [started] = self.starts()
        self.assertEqual(started["worktree"], str(self.worktree))
        self.assertIn(str(self.progress), started["brief"])
        self.assertIn(f"Implement {REPO}#1 and hand off the pushed head with fleet done.", started["brief"])
        self.assertIn("handoff-coder.md", started["brief"])
        self.assertEqual(len(self.leases()), 1)
        self.assertIsNone(self.ticket().blocked)
        self.assertEqual(result["decisions"], [])

    def test_operator_and_orchestrator_reasons_remain_flagged(self):
        self.tracking.rows.append(row(2, status="In Progress") | {"state": "closed"})
        for reason in ("Waiting on: operator to rule on issue:2",
                       "Waiting on: orchestrator to rule on ticket:2",
                       "Waiting on: issue:2 then operator ruling",
                       "Waiting on: ticket:2 and orchestrator approval"):
            with self.subTest(reason=reason):
                self.assertEqual(self.invoke("--blocked", reason)[0], 0)
                with patch.object(self.tracking, "fresh_issue", side_effect=TrackingError("unexpected lookup")):
                    result = self.check()
                self.assertEqual([flag["reason"] for flag in result["decisions"]], [reason])
                self.assertEqual(self.starts(), [])
                self.open_lease(age=0)

    def test_live_coder_owns_the_round_even_with_a_stale_blocked_reason(self):
        self.assertEqual(self.invoke("--blocked", "Waiting on: ticket:2")[0], 0)
        stale = self.ticket()
        self.open_lease(age=0)
        self.assertIsNone(self.ticket().blocked)
        with patch.object(TicketRounds, "ticket_rounds", return_value={1: stale}):
            result = self.check()
        self.assertEqual(result["decisions"], [])
        self.assertEqual(self.starts(), [])

    def test_every_reference_in_a_supported_list_keeps_the_round_parked(self):
        self.tracking.rows.extend([row(2, status="In Progress") | {"state": "closed"},
                                   row(3, status="In Progress")])
        for detail in ("#2/#3", "2/3", "2, 3", "2 and 3", f"2, https://github.com/{REPO}/issues/3"):
            with self.subTest(detail=detail):
                reason = f"Waiting on: issue:{detail}"
                self.assertEqual(self.invoke("--blocked", reason)[0], 0)
                result = self.check()
                self.assertEqual((self.starts(), self.ticket().blocked, result["decisions"]), ([], reason, []))
                self.open_lease(age=0)

    def test_unread_reference_keeps_the_round_parked_and_flagged(self):
        self.tracking.rows.append(row(2, status="In Progress") | {"state": "closed"})
        for detail in ("2 then 3", "2 and https://example.org/work/item", "2 and issue:unknown"):
            with self.subTest(detail=detail):
                reason = f"Waiting on: issue:{detail}"
                self.assertEqual(self.invoke("--blocked", reason)[0], 0)
                result = self.check()
                self.assertEqual(self.starts(), [])
                self.assertIn(detail, result["decisions"][0]["reason"])
                self.open_lease(age=0)

    def test_an_unavailable_reference_is_named_in_the_decision(self):
        reason = "Waiting on: issue:2 and ticket:unknown/project#3"
        self.assertEqual(self.invoke("--blocked", reason)[0], 0)
        self.tracking.rows.append(row(2, status="In Progress") | {"state": "closed"})
        fresh_issue = self.tracking.fresh_issue
        pending = Event()

        def lookup(repo, number):
            if repo == "unknown/project":
                pending.wait(5)
                raise TrackingError("no fresh issues for unknown/project")
            return fresh_issue(repo, number)

        with patch.object(self.tracking, "fresh_issue", side_effect=lookup):
            try:
                self.assertEqual(self.loop.check()["decisions"], [])
                self.assertEqual(self.loop.check()["decisions"], [])
            finally:
                pending.set()
            self.jobs.wait(5)
            result = self.check()
        self.assertEqual([flag["reason"] for flag in result["decisions"]],
                         [f"{reason} (unresolved: unknown/project#3)"])
        self.assertEqual((self.starts(), self.leases(), self.ticket().blocked), ([], [], reason))

    def test_closed_blocker_cannot_resume_until_the_previous_coder_stops(self):
        self.tracking.rows.append(row(2, status="In Progress") | {"state": "closed"})
        orca = self.orcas["mac"]
        refusal = OrcaError("stop failed")
        refusal.refused = True
        with patch.object(orca, "close_terminal", side_effect=refusal):
            self.assertEqual(self.invoke("--blocked", "Waiting on: issue:2")[0], 0)
        self.enterContext(patch.object(orca, "show_terminal", return_value={"terminal": {"connected": True}}))
        with patch.object(orca, "stop_worker", side_effect=refusal) as stop:
            self.check()
            self.assertEqual((stop.call_count, self.starts(), self.leases()), (1, [], []))
        self.clock.now += 61
        self.check()
        self.assertEqual((len(self.starts()), len(self.leases())), (1, 1))

    def test_repeated_automatic_resumes_reach_a_durable_limit(self):
        self.tracking.rows.append(row(2, status="In Progress") | {"state": "closed"})
        owner = None
        for _ in range(3):
            self.assertEqual(self.invoke("--blocked", "Waiting on: issue:2", owner=owner)[0], 0)
            self.check()
            [lease] = self.leases()
            owner = lease.session.dispatch, lease.session.terminal
        self.assertEqual(self.invoke("--blocked", "Waiting on: issue:2", owner=owner)[0], 0)
        result = self.check()
        self.assertEqual((len(self.starts()), self.leases()), (3, []))
        self.assertIn("3 dependency resumes", result["decisions"][0]["reason"])

    def test_existing_parked_rounds_gain_a_resume_budget(self):
        self.tracking.rows.append(row(2, status="In Progress") | {"state": "closed"})
        self.assertEqual(self.invoke("--blocked", "Waiting on: issue:2")[0], 0)
        with open_project(self.project.database) as store:
            store._connection.execute("ALTER TABLE tickets DROP COLUMN resume_rounds")
        self.check()
        self.assertEqual((len(self.starts()), self.ticket().resume_rounds), (1, 1))

    def test_a_reopened_blocker_in_fresh_tracking_prevents_a_stale_snapshot_start(self):
        reason = "Waiting on: issue:2"
        self.assertEqual(self.invoke("--blocked", reason)[0], 0)
        blocker = row(2, status="In Progress")
        self.tracking.rows.append(blocker | {"state": "closed"})
        fresh_issue = self.tracking.fresh_issue

        def lookup(repo, number):
            return blocker if (repo, number) == (REPO, 2) else fresh_issue(repo, number)

        with patch.object(self.tracking, "fresh_issue", side_effect=lookup):
            self.check()
        self.assertEqual((self.starts(), self.leases(), self.ticket().blocked), ([], [], reason))


class ParkedRoundsTest(RoundCase):
    def setUp(self):
        super().setUp()
        self.orca = self.orcas["mac"]
        self.original = self.make_parkable()

    def mails(self):
        return [fields for verb, fields in self.orca.calls if verb == "send_mail"]

    def closed(self):
        return ("close_terminal", {"terminal": self.original.terminal}) in self.orca.calls

    def test_red_ci_wakes_the_same_session_with_the_failed_job(self):
        self.push()
        self.runs(run())
        self.clock.now += 30
        reports = [action for _ in range(4) for action in self.check()["actions"] if action["kind"] == "wake"]
        [report] = reports
        self.assertEqual((report["repository"], report["issue"]), (REPO, 1))
        self.assertRegex(report["state"], r"woke after (2[89]|30) seconds parked")
        self.assertEqual(self.starts(), [])
        self.assertEqual(len(self.mails()), 1)
        [mail] = self.mails()
        self.assertEqual(mail["to"], self.original.terminal)
        self.assertIn(FAILURE, mail["body"])
        self.assertEqual([lease.session for lease in self.leases()], [self.original])
        self.assertFalse(self.closed())

    def test_woken_coder_cannot_hand_back_the_previous_head(self):
        self.push()
        self.runs(run())
        for _ in range(4):
            self.check()
        code, output = self.invoke("--pushed", SHA)
        self.assertEqual(code, 1, output)
        self.assertIn("must push a new head", output)
        self.assertEqual([(lease.session, lease.stage) for lease in self.leases()], [(self.original, "Coding")])
        self.assertEqual((self.ticket().state, self.ticket().source), ("coding", "ci"))
        self.assertFalse(self.closed())

    def test_restarting_a_waking_lease_keeps_the_new_coder_and_round(self):
        self.push()
        self.runs(run())
        self.check()
        self.check()
        [waking] = self.leases()
        self.assertEqual(waking.stage, "Waking")
        replacement = replace(self.original, dispatch="ctx_replacement", terminal="term_replacement")
        with open_project(self.project.database) as store:
            self.assertTrue(store.restart_session(waking, replacement))
        self.check()
        self.assertEqual([(lease.session, lease.stage) for lease in self.leases()], [(replacement, "Coding")])
        self.assertEqual((self.ticket().state, self.ticket().source), ("coding", "ci"))
        self.assertTrue(self.closed())
        self.assertEqual(self.mails(), [])

    def test_replacement_owning_the_same_terminal_keeps_it_open(self):
        self.push()
        self.runs(run())
        self.check()
        self.check()
        replacement = replace(self.original, dispatch="ctx_replacement")
        with open_project(self.project.database) as store:
            self.assertTrue(store.replace_session(1, "coder", replacement, previously=self.original))
        self.check()
        self.assertEqual([(lease.session, lease.stage) for lease in self.leases()], [(replacement, "Coding")])
        self.assertEqual((self.ticket().state, self.ticket().source), ("coding", "ci"))
        self.assertFalse(self.closed())
        self.assertEqual(self.mails(), [])

    def test_wake_that_never_delivered_expires_and_starts_cold(self):
        self.loop.machine = self.loop.machine | {"park_minutes": {"codex": 1}}
        self.push()
        self.runs(run())
        self.check()
        self.check()
        self.clock.now += 90
        for _ in range(4):
            self.check()
        self.assertTrue(self.closed())
        self.assertEqual(self.mails(), [])
        self.assertEqual(len(self.starts()), 1)

    def test_expired_wake_accepts_the_live_completed_mail_receipt(self):
        self.loop.machine = self.loop.machine | {"park_minutes": {"codex": 1}}
        self.push()
        self.runs(run())
        self.check()
        self.check()
        send_mail = self.orca.send_mail

        def lose_response(**fields):
            send_mail(**fields)
            raise OrcaError("mail response lost")

        with patch.object(self.orca, "send_mail", side_effect=lose_response):
            self.check()
        [mail] = self.mails()
        self.clock.now += 90
        receipt = {"state": "completed", "method": "orchestration.send", "receipt": {
            "message": {"id": "msg_fixture"}, "mutation": {},
        }}
        with patch.object(self.orca, "mail_receipt", return_value=receipt) as lookup:
            self.check()
        lookup.assert_called_once_with(mail["request"])
        self.assertEqual([(lease.session, lease.stage) for lease in self.leases()], [(self.original, "Coding")])
        with open_project(self.project.database) as store:
            self.assertIsNone(store.parked_coder(1))
        self.assertEqual(self.mails(), [mail])
        self.assertFalse(self.closed())
        self.assertEqual(self.starts(), [])

    def test_expired_terminal_is_closed_and_the_round_starts_cold(self):
        self.push()
        self.assertFalse(self.closed())
        self.clock.now += 23 * 3600 + 1
        self.accounts.record_pass({AccountKey("mac", "codex", "acct-mac"): UsageReading(self.clock.now, ())},
                                  now=self.clock.now)
        self.runs(run())
        states = [row["state"] for _ in range(4) for row in self.check()["actions"] if row["kind"] == "ci_retry"]
        self.assertIn("starting", states)
        self.assertNotIn("started", states)
        self.assertTrue(any(state.startswith("started cold after ") for state in states))
        self.assertTrue(self.closed())
        self.assertEqual(len(self.starts()), 1)
        self.assertEqual(self.mails(), [])

    def test_exhausted_account_closes_parked_terminal_and_starts_cold(self):
        old = AccountKey("mac", "codex", "acct-mac")
        spare = replace(old, account="acct-spare")
        self.clock.now += 1
        exhausted = UsageWindow("session", 100, self.clock.now + 3600)
        self.accounts.record_pass({old: UsageReading(self.clock.now, (exhausted,)),
                                   spare: UsageReading(self.clock.now, ())}, now=self.clock.now)
        self.push()
        self.assertFalse(self.closed())
        self.runs(run())
        for _ in range(4):
            self.check()
        self.assertTrue(self.closed())
        self.assertEqual(len(self.starts()), 1)
        self.assertEqual([lease.session.account for lease in self.leases()], ["acct-spare"])
        self.assertEqual(self.mails(), [])

    def test_parked_session_gets_no_prompts_or_seat(self):
        self.push()
        self.assertEqual(self.leases(), [])
        self.assertFalse(self.closed())
        self.clock.now += 12 * 60
        self.accounts.record_pass({AccountKey("mac", "codex", "acct-mac"): UsageReading(self.clock.now, ())},
                                  now=self.clock.now)
        self.tracking.rows.append(row(2, body="Tier: normal\nKind: backend\nBranch: `task/b`"))
        self.loop.machine = self.loop.machine | {"limits": {"acct-mac": {"sessions": 1}}}
        for _ in range(3):
            self.check()
        self.assertTrue(all(lease.issue == 2 for lease in self.leases()))
        self.assertEqual(len(self.leases()), 1)
        self.assertFalse(any(verb == "send_text" and fields["terminal"] == self.original.terminal
                             for verb, fields in self.orca.calls))
        self.assertEqual(self.mails(), [])
        self.assertFalse(self.closed())

    def test_post_handoff_stop_hook_accepts_the_parked_owner_without_refreshing_a_lease(self):
        self.push()
        with open_project(self.project.database) as store:
            before = store.parked_coder(1)
        with patch.dict(os.environ, {"FLEET_API_URL": self.url}):
            result = api("leases", {"action": "update", "role": "coder", "dispatch": self.original.dispatch,
                                    "terminal": self.original.terminal, "event": {"kind": "stop"}}, repo=REPO, number=1)
        self.assertIsNone(result)
        self.assertEqual(self.leases(), [])
        with open_project(self.project.database) as store:
            self.assertEqual(store.parked_coder(1), before)

    def test_context_at_handoff_threshold_starts_cold(self):
        self.write_context(350_000)
        self.push()
        self.runs(run())
        for _ in range(4):
            self.check()
        self.assertTrue(self.closed())
        self.assertEqual(len(self.starts()), 1)
        self.assertEqual(self.mails(), [])

    def test_expiry_closes_without_another_round(self):
        self.push()
        self.loop.machine = self.loop.machine | {"park_minutes": {"codex": 1}}
        self.clock.now += 61
        self.check()
        self.assertTrue(self.closed())
        self.assertEqual((self.leases(), self.starts(), self.mails()), ([], [], []))

    def test_lost_mail_receipt_retries_the_same_request(self):
        self.push()
        self.runs(run())
        self.check()
        self.check()
        send = self.orca.send_mail

        def lose_receipt(**arguments):
            send(**arguments)
            raise OrcaError("mail response lost")

        with patch.object(self.orca, "send_mail", side_effect=lose_receipt):
            self.check()
        self.assertEqual(len(self.orca.woken), 1)
        self.clock.now += 61
        for _ in range(2):
            self.check()
        first, retry = self.mails()
        self.assertEqual(first["request"], retry["request"])
        self.assertEqual(len(self.orca.woken), 1)
        self.assertEqual([lease.session for lease in self.leases()], [self.original])
        self.assertEqual(self.starts(), [])

    def test_context_from_another_provider_session_cannot_authorize_a_wake(self):
        self.write_context(None)
        self.write_context(10_000, provider_session="different-session")
        self.push()
        self.runs(run())
        for _ in range(4):
            self.check()
        self.assertTrue(self.closed())
        self.assertEqual(len(self.starts()), 1)
        self.assertEqual(self.mails(), [])
