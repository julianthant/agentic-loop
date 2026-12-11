from dataclasses import replace
from pathlib import Path
from threading import Event, Thread
from time import monotonic, sleep
from unittest.mock import patch

from fleet.loop.run.custody_wake import nudge
from fleet.store import DecisionsStore, custody, open_project
from tests.loop.run.support import LoopCase, row


class CustodyBudgetTest(LoopCase):
    def setUp(self):
        super().setUp()
        self.tracking.rows = [row(issue, "In Progress") for issue in (1, 2, 3)]
        for issue in (1, 2, 3):
            self.open_lease(age=0, issue=issue)
        self.sessions = {lease.issue: lease.session for lease in self.leases()}
        for issue in (1, 2, 3):
            self.hold(issue)

    def hold(self, issue):
        session = self.sessions[issue]
        with open_project(self.project.database, clock=self.clock) as store:
            custody.take(store, "window", issue, dispatch=session.dispatch, terminal=session.terminal)

    def release(self, issue):
        session = self.sessions[issue]
        with open_project(self.project.database, clock=self.clock) as store:
            custody.release(store, "window", issue, dispatch=session.dispatch, terminal=session.terminal)

    def line(self):
        with open_project(self.project.database) as store:
            listed = custody.listing(store, "window")
        return listed["holder"]["issue"], [row["issue"] for row in listed["queue"]]

    def limit(self, extra=""):
        example = Path(__file__).resolve().parents[3] / "docs" / "config" / "fleet.toml"
        (self.dir / "fleet.toml").write_text(example.read_text() + f'\n[custody.window]\nhost = "laptop"\n{extra}')

    def bodies(self):
        return [fields["body"] for name, fields in self.orcas["mac"].calls if name == "send_mail"]

    def warnings(self):
        return [body for body in self.bodies() if "fleet ask" in body]

    def set_since(self, issue, since):
        with open_project(self.project.database) as store, store._transaction():
            store._connection.execute(
                "UPDATE custody SET since = ? WHERE resource = 'window' AND issue = ? AND state = 'held'",
                (since, issue))

    def decisions(self):
        return [flag for flag in self.check()["decisions"] if flag["condition"] == "custody:window"]

    def listed(self):
        return [item.subject for item in DecisionsStore(self.accounts.path).list_decisions() if "window" in item.subject]

    def test_grant_mail_names_the_budget_and_still_says_to_take_before_use(self):
        self.limit()
        self.release(1)
        self.check()
        body = self.bodies()[-1]
        self.assertIn("60", body)
        self.assertIn("fleet custody take window", body)
        self.assertIn("granted", body)
        self.limit("max_minutes = 15\n")
        self.release(2)
        self.check()
        body = self.bodies()[-1]
        self.assertIn("15", body)
        self.assertNotIn("60", body)
        self.assertIn("fleet custody take window", body)
        self.assertIn("granted", body)

    def test_pre_budget_warning_is_mailed_once_per_hold(self):
        self.limit("max_minutes = 5\n")
        self.clock.now += 3 * 60
        self.check()
        self.assertEqual(self.warnings(), [])
        self.clock.now += 60
        self.check()
        self.check()
        self.assertEqual(len(self.warnings()), 1)
        self.assertIn("fleet custody release", self.warnings()[0])
        self.assertIn("fleet ask", self.warnings()[0])
        self.release(1)
        self.set_since(2, self.clock.now)
        self.check()
        self.assertEqual(len(self.warnings()), 1)
        self.set_since(2, self.clock.now - 4 * 60)
        self.check()
        self.check()
        self.assertEqual(len(self.warnings()), 2)

    def test_overdue_decision_names_elapsed_time_and_the_budget_and_keeps_the_hold(self):
        self.limit("max_minutes = 5\n")
        self.clock.now += 299
        self.assertEqual(self.decisions(), [])
        self.clock.now += 121
        flags = self.decisions()
        self.assertEqual([flag["issue"] for flag in flags], [1])
        self.assertIn("7 minutes", flags[0]["reason"])
        self.assertIn("5 minute budget", flags[0]["reason"])
        self.assertEqual(self.line(), (1, [2, 3]))
        self.assertEqual(len(self.listed()), 1)
        nudge(self.loop)
        self.assertEqual(self.decisions(), flags)
        self.assertEqual(len(self.listed()), 1)

    def test_a_check_a_minute_before_the_deadline_sends_the_warning(self):
        self.limit("max_minutes = 5\n")
        self.clock.now += 5 * 60 - 60.1
        self.check()
        self.assertEqual(len(self.warnings()), 1)
        self.clock.now += 60.2
        self.check()
        self.assertEqual(len(self.warnings()), 1)
        self.assertEqual([flag["issue"] for flag in self.decisions()], [1])
        self.assertEqual(self.line(), (1, [2, 3]))

    def test_a_warning_that_runs_after_the_deadline_is_not_sent_or_consumed(self):
        self.limit("max_minutes = 5\n")
        self.clock.now += 5 * 60 - 60.1
        offset = {"seconds": 0}
        base = self.loop.clock
        self.loop.clock = lambda: base() + offset["seconds"]
        ran = {"late": False}
        real = self.jobs.submit

        def submit(key, work, **kwargs):
            if isinstance(key, tuple) and key[1:2] == ("custody",):
                def late():
                    ran["late"] = True
                    offset["seconds"] = 61
                    return work()
                return real(key, late, **kwargs)
            return real(key, work, **kwargs)

        self.jobs.submit = submit
        self.check()
        self.jobs.submit = real
        self.loop.clock = base
        self.assertTrue(ran["late"])
        self.assertEqual(self.warnings(), [])
        self.check()
        self.assertEqual(len(self.warnings()), 1)

    def test_a_successor_is_not_warned_until_it_takes_the_hold(self):
        self.limit("max_minutes = 5\n")
        self.clock.now += 5 * 60 - 60.1
        old = next(lease for lease in self.leases() if lease.issue == 1)
        successor = replace(old.session, dispatch="successor_1", terminal="term_new_1")
        with open_project(self.project.database, clock=self.clock) as store:
            self.assertTrue(store.restart_session(old, successor))
        submitted = []
        real = self.jobs.submit

        def submit(key, work, **kwargs):
            if isinstance(key, tuple) and key[1:2] == ("custody",):
                submitted.append(key)
            return real(key, work, **kwargs)

        self.jobs.submit = submit
        self.check()
        self.jobs.submit = real
        self.assertEqual((submitted, self.warnings()), ([], []))
        with open_project(self.project.database, clock=self.clock) as store:
            self.assertTrue(custody.take(
                store, "window", 1, dispatch=successor.dispatch, terminal=successor.terminal)["granted"])
        self.check()
        self.assertEqual(len(self.warnings()), 1)
        mailed = [fields["to"] for name, fields in self.orcas["mac"].calls
                  if name == "send_mail" and "fleet ask" in fields["body"]]
        self.assertEqual(mailed, ["term_new_1"])

    def test_a_restart_before_the_warning_is_sent_does_not_consume_it(self):
        self.limit("max_minutes = 5\n")
        self.clock.now += 5 * 60 - 60.1
        ran = {"restarted": False}
        real = self.jobs.submit

        def submit(key, work, **kwargs):
            if isinstance(key, tuple) and key[1:2] == ("custody",):
                def before():
                    current = next(lease for lease in self.leases() if lease.issue == 1)
                    successor = replace(current.session, dispatch="successor_1", terminal="term_new_1")
                    with open_project(self.project.database, clock=self.clock) as store:
                        self.assertTrue(store.restart_session(current, successor))
                    ran["restarted"] = True
                    return work()
                return real(key, before, **kwargs)
            return real(key, work, **kwargs)

        self.jobs.submit = submit
        self.check()
        self.jobs.submit = real
        self.assertTrue(ran["restarted"])
        self.assertEqual(self.warnings(), [])
        successor = next(lease for lease in self.leases() if lease.issue == 1).session
        with open_project(self.project.database, clock=self.clock) as store:
            self.assertTrue(custody.take(
                store, "window", 1, dispatch=successor.dispatch, terminal=successor.terminal)["granted"])
        self.check()
        self.assertEqual(len(self.warnings()), 1)
        mailed = [fields["to"] for name, fields in self.orcas["mac"].calls
                  if name == "send_mail" and "fleet ask" in fields["body"]]
        self.assertEqual(mailed, ["term_new_1"])

    def clock_take(self, issue, budget):
        session = self.sessions[issue]
        with open_project(self.project.database, clock=self.clock) as store:
            return custody.take(store, "window", issue, dispatch=session.dispatch, terminal=session.terminal,
                                budget=budget)

    def test_a_partial_minute_past_the_budget_is_over_for_the_take_and_the_loop(self):
        self.limit()
        self.set_since(1, self.clock.now - (60 * 60 + 30))
        result = self.clock_take(1, 60)
        self.assertFalse(result["fresh"])
        self.assertEqual((result["elapsed"], result["left"], result["over"]), (60.5, 0, 0.5))
        self.assertEqual([flag["issue"] for flag in self.decisions()], [1])
        self.assertEqual(self.line(), (1, [2, 3]))

    def test_a_half_minute_budget_is_over_at_expiry_and_stays_held(self):
        self.limit("max_minutes = 0.5\n")
        started = self.clock.now
        self.clock.now = started + 29
        early = self.clock_take(1, 0.5)
        self.assertEqual((early["elapsed"], early["left"], early["over"]), (29 / 60, 0.5 - 29 / 60, 0))
        self.assertNotEqual((early["elapsed"], early["left"]), (0, 0.5))
        self.clock.now = started + 29.9
        self.assertEqual(self.decisions(), [])
        self.clock.now = started + 30
        result = self.clock_take(1, 0.5)
        self.assertEqual(result["budget"], 0.5)
        self.assertEqual((result["elapsed"], result["left"], result["over"]), (0.5, 0, 0))
        self.assertFalse(result["fresh"])
        flags = self.decisions()
        self.assertEqual([flag["issue"] for flag in flags], [1])
        self.assertIn("0.5", flags[0]["reason"])
        self.assertNotIn("for 0 minutes", flags[0]["reason"])
        self.assertEqual(self.line(), (1, [2, 3]))
        self.clock.now = started + 119
        self.assertEqual(self.clock_take(1, 0.5)["over"], 119 / 60 - 0.5)
        self.clock.now = started + 120
        self.assertEqual(self.clock_take(1, 0.5)["over"], 2 - 0.5)

    def test_a_non_finite_budget_falls_back_to_an_hour_the_loop_can_reach(self):
        self.limit("max_minutes = inf\n")
        self.clock.now += 30 * 60
        self.assertEqual(self.decisions(), [])
        result = self.clock_take(1, custody.budget_minutes({"max_minutes": float("inf")}))
        self.assertEqual(result["budget"], 60)
        self.clock.now += 30 * 60
        self.assertEqual([flag["issue"] for flag in self.decisions()], [1])
        self.assertEqual(self.line(), (1, [2, 3]))

    def receipts(self):
        with open_project(self.project.database) as store:
            return store._connection.execute("SELECT seq FROM custody_warnings").fetchall()

    def warn_requests(self):
        return [fields["request"] for name, fields in self.orcas["mac"].calls
                if name == "send_mail" and "fleet ask" in fields["body"]]

    def test_a_deadline_crossed_while_the_store_is_read_is_not_sent_or_consumed(self):
        from fleet.loop.run import custody_wake
        self.limit("max_minutes = 5\n")
        self.clock.now += 5 * 60 - 60.1
        saved = self.clock.now
        deadline = saved + 60.1
        real_open = custody_wake.open_project
        state = {"arm": False}

        def opening(*args, **kwargs):
            if state["arm"]:
                state["arm"] = False
                self.clock.now = deadline + 1
            return real_open(*args, **kwargs)

        real = self.jobs.submit

        def submit(key, work, **kwargs):
            if isinstance(key, tuple) and key[1:2] == ("custody",):
                def wrapped():
                    state["arm"] = True
                    try:
                        return work()
                    finally:
                        self.clock.now = saved
                return real(key, wrapped, **kwargs)
            return real(key, work, **kwargs)

        self.jobs.submit = submit
        with patch.object(custody_wake, "open_project", opening):
            self.check()
        self.jobs.submit = real
        self.assertFalse(state["arm"])
        self.assertEqual((self.warnings(), self.receipts()), ([], []))
        self.check()
        self.assertEqual(len(self.warnings()), 1)

    def test_release_and_retake_at_one_clock_warns_the_new_hold(self):
        self.limit("max_minutes = 5\n")
        pinned = self.clock.now
        self.set_since(1, pinned - 4 * 60)
        keys = []
        real = self.jobs.submit

        def submit(key, work, **kwargs):
            if isinstance(key, tuple) and key[1:2] == ("custody",):
                keys.append(key)
            return real(key, work, **kwargs)

        self.jobs.submit = submit
        self.check()
        self.assertEqual(len(self.warnings()), 1)
        first = self.warn_requests()
        for issue in (1, 2, 3):
            self.release(issue)
        self.assertEqual(self.receipts(), [])
        self.clock.now = pinned - 4 * 60
        self.hold(1)
        with open_project(self.project.database) as store:
            since = store._connection.execute(
                "SELECT since FROM custody WHERE resource = 'window' AND issue = 1 AND state = 'held'"
            ).fetchone()["since"]
        self.assertEqual(since, pinned - 4 * 60)
        self.clock.now = pinned
        self.check()
        self.jobs.submit = real
        second = self.warn_requests()
        self.assertEqual(len(self.warnings()), 2)
        self.assertEqual((len(keys), keys[0] == keys[1]), (2, False))
        self.assertNotEqual(first[0], second[-1])

    def notice_order(self, run):
        before = len(self.orcas["mac"].calls)
        real = self.jobs.submit

        def submit(key, work, **kwargs):
            if isinstance(key, tuple) and key[1:2] == ("custody",):
                def delayed():
                    self.clock.now += 5
                    return work()
                return real(key, delayed, **kwargs)
            return real(key, work, **kwargs)

        self.jobs.submit = submit
        try:
            run()
            self.jobs.wait(5)
        finally:
            self.jobs.submit = real
        kinds = []
        for name, fields in self.orcas["mac"].calls[before:]:
            body = fields.get("body", "") if name == "send_mail" else ""
            kinds += ["grant"] if "fleet custody take" in body else ["warn"] if "fleet ask" in body else []
        return kinds

    def test_a_promotion_grant_precedes_its_warning_between_checks_and_on_the_check(self):
        self.limit("max_minutes = 1\n")
        self.check()
        self.release(1)
        self.set_since(2, self.clock.now)
        self.assertEqual(self.notice_order(lambda: nudge(self.loop)), ["grant", "warn"])
        self.release(2)
        self.set_since(3, self.clock.now)
        self.assertEqual(self.notice_order(self.check), ["grant", "warn"])

    def test_an_overdue_hold_released_before_the_next_check_is_decided_once(self):
        self.limit("max_minutes = 5\n")
        self.set_since(1, self.clock.now - (5 * 60 + 30))
        self.release(1)
        flags = self.decisions()
        self.assertEqual([flag["issue"] for flag in flags], [1])
        self.assertEqual(flags[0]["reason"], "has held window for 5.5 minutes of a 5 minute budget")
        self.assertEqual(self.line(), (2, [3]))
        self.assertEqual(len(self.listed()), 1)
        self.decisions()
        self.assertEqual((len(self.listed()), self.line()), (1, (2, [3])))

    def test_the_loop_nudges_custody_between_periodic_checks(self):
        stop, nudged = Event(), []

        def spy(loop):
            nudged.append(loop.next_check_at)
            stop.set()

        with patch("fleet.loop.run.custody_wake.nudge", spy):
            runner = Thread(target=self.loop.run, args=(stop,), kwargs={"poll": 0.01})
            runner.start()
            self.addCleanup(stop.set)
            self.addCleanup(runner.join, 5)
            deadline = monotonic() + 5
            while not nudged and monotonic() < deadline:
                sleep(0.01)
        self.assertTrue(nudged)
        self.assertGreater(nudged[0], self.clock.now)
