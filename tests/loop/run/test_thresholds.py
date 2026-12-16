from dataclasses import replace

from fleet.loop.run import Loop
from fleet.loop.run.briefs import worker_brief
from fleet.loop.run.custody import replacement_lock
from fleet.loop.run.inputs import read_ticket
from fleet.orca.adapter import OrcaError
from fleet.store import LeaseSession, open_project
from fleet.store.accounts import AccountKey, UsageReading, UsageWindow

from .support import MACHINE, REPO, ROUTE, LoopCase, quiet_pull, row

LIMITS = {"acct-plus": {"one_session": {"session": 85, "weekly_above": 90}}}


class ThresholdMoveTests(LoopCase):
    def setUp(self):
        super().setUp()
        self.loop = Loop([self.project], self.tracking, self.orcas, self.accounts, {**MACHINE, "limits": LIMITS},
                         run="run_fleet", clock=self.clock, jobs=self.jobs, log=self.logs.append,
                         read_usage=self.read_usage, pull=quiet_pull)
        self.tracking.rows = [row(1, status="In Progress"), row(2, status="In Progress")]
        self.lease(1, age=300)
        self.lease(2, age=60)

    def usage(self, *names, session=87, spare=None):
        rates = {name: session for name in names}
        if spare is not None:
            rates["acct-spare"] = spare
        readings = {AccountKey("mac", "codex", name): UsageReading(
            self.clock.now, (UsageWindow("session", used, None), UsageWindow("weekly", 10, None)))
            for name, used in rates.items()}
        self.accounts.record_pass(readings, now=self.clock.now)

    def lease(self, issue, *, age, account="acct-plus"):
        session = LeaseSession(f"ctx_{issue}", f"term_{issue}", "mac", account, ROUTE, "normal")
        orca = self.orcas["mac"]
        orca.lease_terminals = getattr(orca, "lease_terminals", {}) | {session.dispatch: session.terminal}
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

    def test_a_resting_session_is_told_once_to_resume_when_its_account_drops_under_the_threshold(self):
        self.usage("acct-plus")
        self.check()
        self.clock.now += 1
        self.usage("acct-plus", session=50)
        self.assertEqual(self.moves(self.check()), [])
        self.check()
        self.assertEqual([prompt["terminal"] for prompt in self.prompts()], ["term_2", "term_2"])
        self.assertIn("carry on working", self.prompts()[1]["text"])

    def test_a_session_told_to_move_is_told_again_when_a_seat_frees_after_it_was_taken(self):
        self.usage("acct-plus", "acct-spare")
        self.check()
        self.usage("acct-plus")
        self.assertEqual(self.moves(self.check())[0][1][:8], "resting:")
        self.usage("acct-plus", "acct-spare")
        self.assertEqual(self.moves(self.check())[0][1][:7], "moving:")
        self.assertEqual([prompt["terminal"] for prompt in self.prompts()], ["term_2", "term_2"])
        self.assertTrue(all("fleet handoff" in prompt["text"] for prompt in self.prompts()))

    def test_a_move_rests_while_a_pending_switch_holds_the_only_free_seat(self):
        self.tracking.rows.append(row(3, status="In Progress", body="Tier: normal\nKind: backend\nBranch: `task/c`"))
        self.lease(3, age=30, account="acct-mac")
        self.loop.machine = {**self.loop.machine, "limits": LIMITS | {"acct-spare": {"sessions": 1}}}
        self.accounts.record_pass({
            AccountKey("mac", "codex", name): UsageReading(
                self.clock.now, (UsageWindow("session", used, self.clock.now + 3600),))
            for name, used in (("acct-plus", 87), ("acct-mac", 100), ("acct-spare", 10))}, now=self.clock.now)
        start = self.orcas["mac"].start_worker

        def lost_receipt(**fields):
            start(**fields)
            raise OrcaError("lost launch receipt")

        self.orcas["mac"].start_worker = lost_receipt
        for _ in range(2):
            [(issue, state)] = self.moves(self.check())
            self.assertEqual(issue, 2)
            self.assertTrue(state.startswith("resting:"), state)

    def renew(self, issue):
        with open_project(self.project.database, clock=self.clock) as store:
            store.update_lease(issue, "coder", dispatch=f"ctx_{issue}", terminal=f"term_{issue}")

    def kinds(self, result, issue):
        return [(action["kind"], action["state"]) for action in result["actions"] if action["issue"] == issue]

    def test_a_resting_session_renews_its_own_lease_on_the_loop_prompt_and_is_not_restarted(self):
        self.usage("acct-plus")
        self.check()
        for _ in range(2):
            self.clock.now += 11 * 60
            self.renew(1)
            result = self.check()
            self.assertIn(("prompt", "started"), self.kinds(result, 2))
            self.renew(2)
        self.clock.now += 5 * 60
        self.renew(1)
        result = self.check()
        self.assertEqual([kind for kind, _ in self.kinds(result, 2)], ["move"])
        lease_prompts = [p for p in self.prompts() if p["terminal"] == "term_2" and "lease update now" in p["text"]]
        self.assertEqual((len(lease_prompts), self.orcas["mac"].workers), (2, []))

    def test_a_session_that_dies_while_resting_is_restarted_only_on_a_seat_the_cap_allows(self):
        self.usage("acct-plus")
        self.check()
        self.clock.now += 16 * 60
        self.usage("acct-plus")
        self.renew(1)
        [(kind, state)] = self.kinds(self.check(), 2)
        self.assertEqual(kind, "restart")
        self.assertTrue(state.startswith("waiting: ") and "acct-plus: one session at 5-hour 87% >= 85%" in state,
                        state)
        self.usage("acct-plus", "acct-spare")
        self.assertEqual(self.kinds(self.check(), 2)[0][0], "restart")
        restarted = next(lease for lease in self.leases() if lease.issue == 2)
        self.assertEqual(restarted.session.account, "acct-spare")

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
        brief = worker_brief(self.project, info, restarted=True)
        self.assertIn(str(self.project.root / "roadmap" / "tickets" / "1" / "handoff-coder.md"), brief)

    def turn(self, kind):
        with open_project(self.project.database, clock=self.clock) as store:
            store.update_lease(1, "coder", dispatch="ctx_1", terminal="term_1", event={"kind": kind})

    def test_last_call_moves_an_idle_coder_to_another_seat_in_the_same_worktree(self):
        orca = self.orcas["mac"]
        worktree = orca.ensure_worktree(repo=self.project.hosts["mac"], branch="task/a", base="main", issue=1)
        self.usage("acct-plus", session=98, spare=10)
        self.check()
        self.clock.now += 60
        self.turn("stop")
        self.clock.now += 299
        self.check()
        self.assertEqual(orca.workers, [])

        self.clock.now += 1
        self.assertIn((1, "queued"), self.moves(self.check()))
        successor = next(lease for lease in self.leases() if lease.issue == 1)
        self.assertEqual((successor.session.account, successor.session.tier, successor.restarts),
                         ("acct-spare", "normal", 1))
        [worker] = orca.workers
        self.assertEqual(worker["worktree"], worktree)
        [brief] = [fields["brief"] for name, fields in orca.calls if name == "start_worker"]
        self.assertIn("handoff-coder.md", brief)
        self.assertIn("progress.md", brief)
        self.assertTrue(any(issue == 1 and state.startswith("started: ") for issue, state in self.moves(self.check())))

    def test_a_new_turn_resets_the_last_call_idle_window(self):
        self.usage("acct-plus", session=98, spare=10)
        self.check()
        self.turn("stop")
        self.clock.now += 299
        self.turn("prompt")
        self.clock.now += 1
        self.check()
        self.assertEqual(self.orcas["mac"].workers, [])
        self.turn("stop")
        self.clock.now += 299
        self.check()
        self.assertEqual(self.orcas["mac"].workers, [])
        self.clock.now += 1
        self.assertIn((1, "queued"), self.moves(self.check()))

    def test_last_call_waits_for_another_seat_and_retries_each_check(self):
        self.usage("acct-plus", session=98)
        self.check()
        self.turn("stop")
        self.clock.now += 300
        for delay in (0, 60, 600):
            self.clock.now += delay
            self.usage("acct-plus", session=98)
            [state] = [state for issue, state in self.moves(self.check()) if issue == 1]
            self.assertTrue(state.startswith("waiting: idle after last call"), state)
            self.assertEqual(self.orcas["mac"].workers, [])

        self.usage("acct-plus", session=98, spare=10)
        self.assertIn((1, "queued"), self.moves(self.check()))
        self.assertEqual(next(lease for lease in self.leases() if lease.issue == 1).session.account, "acct-spare")

    def test_a_manual_handoff_wins_if_it_already_holds_the_replacement_lock(self):
        self.usage("acct-plus", session=98, spare=10)
        self.check()
        self.turn("stop")
        self.clock.now += 300
        incumbent = next(lease for lease in self.leases() if lease.issue == 1).session
        successor = replace(incumbent, dispatch="ctx_handoff", terminal="term_handoff", account="acct-spare")
        with replacement_lock(self.project.database, 1, "coder"):
            self.assertIn((1, "queued"), self.moves(self.loop.check()))
            with open_project(self.project.database, clock=self.clock) as store:
                store.replace_session(1, "coder", successor, previously=incumbent, log="handed_off")
        self.jobs.wait(5)

        self.check()
        self.assertEqual(next(lease for lease in self.leases() if lease.issue == 1).session, successor)
        self.assertEqual(self.orcas["mac"].workers, [])


class ReviewerMoveTests(LoopCase):
    OPUS = "claude/opus/medium"

    def setUp(self):
        super().setUp()
        machine = {**MACHINE, "limits": LIMITS, "tiers": {**MACHINE["tiers"], "normal": [ROUTE, self.OPUS]},
                   "accounts": {**MACHINE["accounts"], "acct-claude": {"agent": "claude", "hosts": ["mac"]}}}
        self.loop = Loop([self.project], self.tracking, self.orcas, self.accounts, machine,
                         run="run_fleet", clock=self.clock, jobs=self.jobs, log=self.logs.append,
                         read_usage=self.read_usage, pull=quiet_pull)
        self.tracking.rows = [row(1, status="In Progress"), row(2, status="In Progress")]
        older = LeaseSession("ctx_older", "term_older", "mac", "acct-plus", ROUTE, "normal")
        with open_project(self.project.database, clock=lambda: self.clock.now - 300) as store:
            store.open_lease(2, "coder", repository=REPO, stage="Coding", session=older)
        coder = LeaseSession("ctx_coder", "term_coder", "mac", "acct-spare", ROUTE, "normal")
        reviewer = LeaseSession("ctx_review", "term_review", "mac", "acct-plus", ROUTE, "normal")
        with open_project(self.project.database, clock=lambda: self.clock.now - 60) as store:
            store.open_lease(1, "coder", repository=REPO, stage="Reviewing", session=coder)
            store.open_lease(1, "reviewer", repository=REPO, stage="Reviewing", session=reviewer, commit="abc123")
            store._connection.execute("INSERT INTO head_authors VALUES (1, 'abc123', ?)", (ROUTE,))
            store._connection.commit()

    def usage(self, sessions):
        self.accounts.record_pass({
            key: UsageReading(self.clock.now, (UsageWindow("session", used, None), UsageWindow("weekly", 10, None)))
            for key, used in sessions.items()}, now=self.clock.now)

    def moves(self, result):
        return [(action["role"], action["state"]) for action in result["actions"] if action["kind"] == "move"]

    def pending_reroute(self):
        with open_project(self.project.database) as store:
            coder = next(lease for lease in store.list_leases() if (lease.issue, lease.role) == (1, "coder"))
            store.replace_session(1, "coder", replace(coder.session, account="", route=self.OPUS))

    def test_a_resting_reviewer_wakes_when_only_the_pending_reroute_target_frees(self):
        self.pending_reroute()
        busy = {AccountKey("mac", "codex", "acct-plus"): 87, AccountKey("mac", "codex", "acct-mac"): 100,
                AccountKey("mac", "codex", "acct-spare"): 100}
        self.usage(busy)

        [(role, state)] = self.moves(self.check())
        self.assertEqual(role, "reviewer")
        self.assertTrue(state.startswith("resting:"), state)
        self.assertIn("quota exhausted", state)

        self.usage(busy | {AccountKey("mac", "claude", "acct-claude"): 10})

        self.assertEqual(self.moves(self.check()), [("reviewer", "moving: acct-plus: one session at 5-hour 87% >= 85%")])

    def test_a_resting_reviewer_moves_when_only_the_head_author_model_has_capacity(self):
        self.pending_reroute()
        with open_project(self.project.database) as store, store._connection as connection:
            connection.execute("INSERT OR REPLACE INTO head_authors VALUES (1, 'abc123', ?)", (self.OPUS,))
        self.usage({AccountKey("mac", "codex", "acct-plus"): 87, AccountKey("mac", "codex", "acct-mac"): 100,
                    AccountKey("mac", "codex", "acct-spare"): 100, AccountKey("mac", "claude", "acct-claude"): 10})

        self.assertEqual(self.moves(self.check()), [("reviewer", "moving: acct-plus: one session at 5-hour 87% >= 85%")])

    def test_a_legacy_reviewer_can_move_to_an_earlier_coder_model(self):
        with open_project(self.project.database) as store, store._connection as connection:
            connection.execute("DELETE FROM coder_sessions WHERE issue = 1")
            connection.execute("DELETE FROM head_authors WHERE issue = 1")
            connection.execute("INSERT INTO coder_routes VALUES (1, ?)", (self.OPUS,))
        self.usage({AccountKey("mac", "codex", "acct-plus"): 87, AccountKey("mac", "codex", "acct-mac"): 100,
                    AccountKey("mac", "claude", "acct-claude"): 10})

        self.assertEqual(self.moves(self.check()), [("reviewer", "moving: acct-plus: one session at 5-hour 87% >= 85%")])

    def test_a_reviewer_lease_without_a_recorded_author_rests_even_with_free_seats(self):
        self.pending_reroute()
        with open_project(self.project.database) as store, store._connection as connection:
            connection.execute("DELETE FROM head_authors")
        self.usage({AccountKey("mac", "codex", "acct-plus"): 87, AccountKey("mac", "claude", "acct-claude"): 10})

        [(role, state)] = self.moves(self.check())

        self.assertEqual(role, "reviewer")
        self.assertTrue(state.startswith("resting:"), state)
        self.assertIn("no recorded author for the reviewed head", state)
