from contextlib import ExitStack, nullcontext
from functools import partial
from unittest.mock import patch

from fleet.github.client import GitHubError
from fleet.loop.run.custody import LAUNCH_HOLD_SECONDS
from fleet.orca import OrcaError
from fleet.store import open_project, seats
from fleet.store.accounts import AccountKey, UsageReading
from fleet.tracking.api import Tracking

from .test_review_rounds import ReviewCase
from .test_rounds import SHA, run

MOVED = "8" * 40
ANSWER = "use the saved value"


class Crash(Exception):
    pass


class ReviewCustodyTest(ReviewCase):
    def answer(self, dispatch, question="q-1"):
        with open_project(self.project.database) as store:
            store._connection.execute("INSERT INTO questions VALUES (?, 1, 'reviewer', ?, NULL, NULL, 1)",
                                      (question, dispatch))
            store._connection.commit()
            return question

    def save_answer(self, question):
        with open_project(self.project.database) as store:
            store._connection.execute("UPDATE questions SET answer = ? WHERE id = ?", (ANSWER, question))
            store._connection.commit()

    def kill(self, lease):
        for worker in self.orcas["mac"].workers:
            if worker["dispatchId"] == lease.session.dispatch:
                worker["state"] = "stopped"
        with open_project(self.project.database) as store:
            store._connection.execute("UPDATE leases SET updated_at = ?, harness = NULL WHERE role = 'reviewer'",
                                      (self.clock.now - 100_000,))
            store._connection.commit()

    def interrupt_start(self, step, *, proven=True, verdict=False):
        self.green()
        old = self.reviewer()
        if verdict:
            question = self.answer(old.session.dispatch)
            self.assertTrue(self.verdict("FIX")["accepted"])
            self.save_answer(question)
        self.kill(old)
        orca, accounts = self.orcas["mac"], self.loop.accounts
        admit = accounts.admit
        if not proven:
            orca.workers[0]["state"] = "ready"

        def admitted(*args, **kwargs):
            admit(*args, **kwargs)
            raise Crash(step)

        def lost(**launch):
            launch["before_start"]()
            raise OrcaError("connection lost before issue")

        interruption = {
            "before_reserve": patch.object(accounts, "admit", side_effect=Crash(step)),
            "admit": patch.object(accounts, "admit", side_effect=admitted),
            "intent": patch.object(orca, "start_worker", side_effect=lost),
            "refusal": patch.object(orca, "start_worker", side_effect=lost),
            "dispatch": patch("fleet.loop.run.reviews.bind_review", side_effect=Crash(step)),
        }[step]
        with interruption, (nullcontext() if proven else
                            patch("fleet.loop.run.review_custody.stop_confirmed", return_value=True)):
            self.check()
        with open_project(self.project.database) as store:
            attempt = store.review_attempt(1)
        self.assertEqual((attempt.phase, attempt.expected), ("starting", old.session.dispatch))
        return old, attempt.request

    def custody(self, old):
        result = self.check()
        successors = [lease for lease in self.leases()
                      if lease.role == "reviewer" and lease.session.dispatch != old.session.dispatch]
        actions = [action["state"] for action in result["actions"] if action["issue"] == old.issue]
        return successors, [flag for flag in result["decisions"] if flag["issue"] == old.issue], actions

    def wait_out(self, seconds):
        self.clock.now += seconds
        self.accounts.record_pass({AccountKey("mac", "codex", "acct-mac"): UsageReading(self.clock(), ())},
                                  now=self.clock())

    def live_reviewers(self):
        return [worker for worker in self.orcas["mac"].workers if worker["state"] != "stopped"]

    def test_every_interrupted_start_ends_in_one_successor_or_one_decision(self):
        for step in ("before_reserve", "admit", "intent", "dispatch", "refusal"):
            for leased in (True, False):
                for proven in (True, False):
                    with self.subTest(step=step, leased=leased, proven=proven):
                        self.setUp()
                        with patch("fleet.loop.run.actions.time", self.clock):
                            old, request = self.interrupt_start(step, proven=proven)
                        if not leased:
                            with open_project(self.project.database) as store:
                                self.assertTrue(store.delete_lease(1, "reviewer", session=old.session))
                        workers = self.orcas["mac"].workers
                        before = [worker["dispatchId"] for worker in workers]
                        self.wait_out(LAUNCH_HOLD_SECONDS + 1)
                        refused = patch.object(self.loop.accounts, "admit", return_value=(None, "account held"))
                        unprovable = ExitStack()
                        if not proven:
                            for module in ("review_custody", "custody"):
                                unprovable.enter_context(patch(f"fleet.loop.run.{module}.stop_confirmed",
                                                               return_value=False))
                        timed_store = partial(open_project, clock=self.clock)
                        with unprovable, patch("fleet.loop.run.reviews.open_project", timed_store):
                            first = refused if step == "refusal" else nullcontext()
                            if step == "dispatch" and proven:
                                first = patch("fleet.loop.run.review_custody.stop_reserved_reviewer", return_value=False)
                            with first as admission:
                                self.check()
                                if step == "refusal" and proven:
                                    admission.assert_called()
                                    self.assertEqual([w["dispatchId"] for w in workers], before)
                            if step == "dispatch" and proven:
                                self.assertEqual([w["dispatchId"] for w in workers], before)
                                _, dispatched = workers
                                dispatched["state"] = "stopped"
                                self.loop.accounts.reservations(seats.record_exit, dispatched["dispatchId"], self.clock(),
                                                                host="mac", terminal=dispatched["terminal"])
                            self.wait_out(121)
                            self.check()
                            settled = None
                            for _ in range(4):
                                self.clock.now += 61
                                successors, decisions, actions = self.custody(old)
                                self.assertEqual(len(successors) + len(decisions), 1, actions)
                                if proven:
                                    self.assertEqual((len(successors), decisions), (1, []), actions)
                                    successor = successors[0]
                                    self.assertEqual(successor.commit, SHA)
                                    if settled is None:
                                        settled = successor.session.dispatch
                                    self.assertEqual(successor.session.dispatch, settled)
                                    self.assertEqual([w["dispatchId"] for w in self.live_reviewers()], [settled])
                                    self.assertEqual([w["dispatchId"] for w in workers], before + [settled])
                                else:
                                    self.assertEqual(successors, [])
                                    self.assertEqual([w["dispatchId"] for w in workers], before)
                                    self.assertIn(request, decisions[0]["reason"])
                                    self.assertIn(SHA[:7], decisions[0]["reason"])
                                    self.assertIn(old.session.dispatch, decisions[0]["reason"])
                        self.assertEqual(self.ticket().state, "reviewing")

    def test_old_terminal_exit_cannot_clear_a_live_incumbent_on_the_same_dispatch(self):
        for leased in (True, False):
            with self.subTest(leased=leased):
                self.setUp()
                old, request = self.interrupt_start("intent", proven=False)
                session = old.session
                self.loop.accounts.reservations(seats.record_exit, session.dispatch, self.clock(),
                                                host=session.host, terminal=session.terminal)
                self.orcas["mac"].workers[0]["terminal"] = "current"
                with open_project(self.project.database) as store:
                    store._connection.execute("UPDATE leases SET terminal = 'current' WHERE role = 'reviewer'")
                    store._connection.commit()
                    if not leased:
                        current = self.reviewer()
                        self.loop.accounts.reservations(seats.predecessor, self.project.database, current,
                                                        request, 0, register_only=True)
                        self.assertTrue(store.delete_lease(1, "reviewer", session=current.session))
                self.wait_out(LAUNCH_HOLD_SECONDS + 1)
                starts = self.reviewers()
                with patch("fleet.loop.run.review_custody.stop_confirmed", return_value=False):
                    self.check()
                    for _ in range(3):
                        successors, decisions, actions = self.custody(old)
                        self.assertEqual((successors, len(decisions)), ([], 1), actions)
                        self.assertIn(session.dispatch, decisions[0]["reason"])
                        self.assertIn(request, decisions[0]["reason"])
                        self.assertEqual(self.reviewers(), starts)
                        self.assertEqual([w["terminal"] for w in self.live_reviewers()], ["current"])

    def test_stale_reviewer_needs_covered_dispatch_absence_before_one_successor(self):
        self.loop.machine = self.loop.machine | {"goal_first": ("codex",)}
        self.green()
        old = self.reviewer()
        self.kill(old)
        session = old.session
        orca = self.orcas["mac"]
        api = Tracking({}, None, accounts_database=self.accounts.path)
        listing = {"hostScope": {"hostIds": ["local"]}, "terminals": []}
        original, show = orca.call, orca.show_terminal

        def commands(*args, **kwargs):
            if args[:2] == ("terminal", "list"):
                self.assertEqual(args[2:4], ("--worktree", f"path:{self.worktree}"))
                return listing
            return original(*args, **kwargs)

        def show_current(handle, **kw):
            if handle == session.terminal:
                raise OrcaError("stale handle", "terminal_handle_stale")
            return show(handle, **kw)

        with (patch.object(orca, "call", side_effect=commands),
              patch.object(orca, "show_terminal", side_effect=show_current)):
            decision = None
            moved = {"dispatchId": session.dispatch, "handle": "other"}
            for rows, truncated in (([moved], False), ([], True), ([{"handle": "unknown"}], False)):
                listing.update(terminals=rows, truncated=truncated)
                self.check()
                self.wait_out(61)
                result = self.check()
                flags = api.read("loop", None, None)["result"]["decisions"]
                self.assertEqual(len(flags), 1, result["actions"])
                self.assertEqual(flags[0]["issue"], old.issue)
                self.assertIn(session.dispatch, flags[0]["reason"])
                decision = decision or flags[0]
                self.assertEqual(flags[0], decision)
                self.assertFalse(self.accounts.reservations(seats.verified_exit, session.dispatch, session.host, session.terminal))
                self.assertEqual(self.reviewer().session, session)
                self.assertEqual(len(self.reviewers()), 1)
            listing.update(terminals=[], truncated=False)
            self.check()
            self.clock.now += 1
            self.check()
        self.assertTrue(self.accounts.reservations(seats.verified_exit, session.dispatch, session.host, session.terminal))
        self.assertNotEqual(self.reviewer().session.dispatch, session.dispatch)
        self.assertEqual(len(self.reviewers()), 2)
        self.assertEqual(api.read("loop", None, None)["result"]["decisions"], [])

    def test_stale_reviewer_close_records_exit_on_the_first_covered_listing(self):
        self.green()
        old = self.reviewer()
        self.kill(old)
        orca = self.orcas["mac"]
        orca.workers[0]["state"] = "ready"
        listing = {"hostScope": {"hostIds": ["local"]}, "terminals": []}
        with (patch.object(orca, "stop_worker", side_effect=OrcaError("stale", "terminal_handle_stale")),
              patch.object(orca, "call", return_value=listing)):
            self.check()
        session = old.session
        self.assertTrue(self.accounts.reservations(seats.verified_exit, session.dispatch, session.host, session.terminal))
        self.assertNotEqual(self.reviewer().session.dispatch, session.dispatch)
        self.assertEqual(len(self.reviewers()), 2)

    def test_a_stale_incumbent_handle_reuses_its_recorded_exit(self):
        old, _ = self.interrupt_start("intent")
        self.clock.now += LAUNCH_HOLD_SECONDS + 1
        with patch.object(self.orcas["mac"], "stop_target", side_effect=OrcaError("stale", "terminal_handle_stale")):
            self.check()
        new = self.reviewer()
        self.assertNotEqual(new.session.dispatch, old.session.dispatch)
        self.assertEqual((new.commit, self.ticket().state, len(self.reviewers())), (old.commit, "reviewing", 2))

    def test_interrupted_verdict_replacement_delivers_the_answer_before_settling_once(self):
        old, _ = self.interrupt_start("intent", verdict=True)
        self.clock.now += LAUNCH_HOLD_SECONDS + 1
        self.assertEqual((self.ticket().state, self.coders(), self.delivered()), ("reviewing", [], set()))
        self.check()
        successor = self.reviewer()
        self.assertNotEqual(successor.session, old.session)
        self.assertEqual((successor.stage, successor.commit), ("Verdict", old.commit))
        self.assertEqual((self.ticket().state, self.coders()), ("reviewing", []))
        self.clock.now = successor.updated_at
        for _ in range(6):
            self.check()
        self.assertEqual(len(self.reviewers()), 2)
        self.assertEqual(self.delivered(), {successor.session.terminal})
        self.assertEqual((self.ticket().state, self.ticket().fix_rounds, len(self.coders())), ("coding", 1, 1))
        self.comment.assert_called_once()

    def hold(self, question=None):
        self.tracking.rows[0]["card"]["stage"] = {"name": "Needs you"}
        with open_project(self.project.database) as store:
            op = store.begin_link(1, question) if question else store.begin_operator_hold(1)
            store.settle_hold(1, op, True)

    def stopped(self, dispatch):
        return [call for verb, call in self.orcas["mac"].calls if verb == "stop_worker" and call.get("dispatch") == dispatch]

    def delivered(self):
        return {call.get("to", call.get("terminal")) for verb, call in self.orcas["mac"].calls
                if verb in ("send_mail", "send_text") and ANSWER in call.get("body", call.get("text", ""))}

    def test_an_answer_saved_before_retirement_keeps_a_live_reviewer_until_it_is_delivered(self):
        self.green()
        lease = self.reviewer()
        question = self.answer(lease.session.dispatch)
        self.assertTrue(self.verdict("FIX")["accepted"])
        self.save_answer(question)
        for _ in range(3):
            self.check()
        self.assertEqual(([held.stage for held in self.leases()], self.coders()), (["Verdict"], []))
        self.assertEqual(self.stopped(lease.session.dispatch), [])
        with open_project(self.project.database) as store:
            store.question_delivered(question, lease.session.dispatch)
        for _ in range(3):
            self.check()
        self.assertEqual((self.ticket().state, self.ticket().fix_rounds, len(self.coders())), ("coding", 1, 1))

    def test_a_dead_reviewer_with_an_undelivered_answer_is_replaced_in_place_and_settles_once(self):
        self.green()
        lease = self.reviewer()
        question = self.answer(lease.session.dispatch)
        self.assertTrue(self.verdict("FIX")["accepted"])
        self.save_answer(question)
        self.kill(lease)
        for _ in range(6):
            self.check()
        first, successor = self.reviewers()
        [terminal] = self.delivered()
        self.assertNotEqual(terminal, lease.session.terminal)
        self.assertEqual(self.orcas["mac"].titles[terminal], successor["title"])
        self.assertEqual((self.ticket().state, self.ticket().fix_rounds, len(self.coders())), ("coding", 1, 1))

    def test_a_resolved_linked_question_hold_lets_a_dead_reviewer_recover(self):
        self.green()
        lease = self.reviewer()
        question = self.answer(lease.session.dispatch)
        self.hold(question)
        self.save_answer(question)
        self.kill(lease)
        for _ in range(3):
            self.check()
        self.assertNotEqual(self.reviewer().session.dispatch, lease.session.dispatch)
        self.assertEqual(self.delivered(), {self.reviewer().session.terminal})

    def test_an_operator_hold_or_an_unanswered_link_keeps_the_dead_reviewer(self):
        for answered, question in ((True, None), (False, "q-2")):
            with self.subTest(answered=answered, question=question):
                self.setUp()
                self.green()
                lease = self.reviewer()
                asked = self.answer(lease.session.dispatch, question or "q-1")
                self.hold(question)
                if answered:
                    self.save_answer(asked)
                self.kill(lease)
                for _ in range(3):
                    self.check()
                self.assertEqual(self.reviewer().session, lease.session)

    def test_a_moved_branch_holds_ui_clearance_with_one_decision(self):
        self.tracking.rows[0]["body"] = "Tier: normal\nKind: ui\nBranch: `task/a`"
        self.push()
        self.remote_head.return_value = MOVED
        self.runs(run(conclusion="success"))
        for _ in range(3):
            result = self.check()
        self.assertEqual(self.ticket().state, "ci_green")
        self.assertEqual([entry["reason"][:30] for entry in result["decisions"]], ["task/a moved from the handed-o"])

    def test_an_unavailable_head_defers_ui_clearance(self):
        self.tracking.rows[0]["body"] = "Tier: normal\nKind: ui\nBranch: `task/a`"
        self.push()
        self.remote_head.side_effect = GitHubError("GitHub is down")
        self.runs(run(conclusion="success"))
        for _ in range(3):
            self.check()
        self.assertEqual((self.ticket().state, self.ticket().blocked, self.leases()), ("ci_green", None, []))

    def test_a_moved_branch_after_a_fix_verdict_starts_no_fix_coder(self):
        self.green()
        self.assertTrue(self.verdict("FIX")["accepted"])
        self.check()
        self.assertEqual(self.ticket().state, "fix")
        self.remote_head.return_value = MOVED
        for _ in range(3):
            result = self.check()
        self.assertEqual((self.coders(), self.ticket().state), ([], "fix"))
        self.assertIn("moved from the handed-off", result["decisions"][0]["reason"])

    def test_a_moved_branch_holds_a_dead_reviewer_replacement_with_one_decision_while_leased(self):
        self.green()
        lease = self.reviewer()
        self.kill(lease)
        self.remote_head.return_value = MOVED
        for _ in range(3):
            result = self.check()
        self.assertEqual(self.reviewer().session, lease.session)
        self.assertEqual(len(self.reviewers()), 1)
        self.assertEqual(len(result["decisions"]), 1)
        self.assertIn("moved from the handed-off", result["decisions"][0]["reason"])

    def test_a_branch_moved_during_a_slow_reviewer_start_binds_nothing(self):
        start = self.orcas["mac"].start_worker

        def slow(**launch):
            started = start(**launch)
            self.remote_head.return_value = MOVED
            return started
        self.orcas["mac"].start_worker = slow
        self.green()
        self.assertEqual([lease.role for lease in self.leases()], [])
        with open_project(self.project.database) as store:
            self.assertIsNone(store.review_attempt(1))
        self.assertIn("moved from the handed-off", self.ticket().blocked)
