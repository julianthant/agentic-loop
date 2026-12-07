from threading import Event
from unittest.mock import patch

from fleet.loop.run import Loop
from fleet.orca.advisor import git, prepare_checkout
from fleet.store import LeaseSession, open_project

from .support import REPO, LoopCase, row


class ReleaseTest(LoopCase):
    def test_held_and_non_work_coder_leases_are_released_without_prompt_or_restart(self):
        held, needs_you, feature, untyped = [row(number, status="In Progress") for number in range(1, 5)]
        held["labels"] = [{"name": "later"}]
        needs_you["card"]["stage"] = {"name": "Needs you"}
        feature["type"] = {"name": "Feature"}
        untyped["type"] = None
        self.tracking.rows = [held, needs_you, feature, untyped]
        for number, age in enumerate((60, 11 * 60, 16 * 60, 16 * 60), 1):
            self.open_lease(issue=number, age=age)

        first = self.check()["actions"]
        second = self.check()["actions"]

        self.assertEqual(self.leases(), [])
        self.assertEqual({(action["issue"], action["state"]) for action in first + second
                          if action["kind"] == "release" and action["state"] == "released: held"},
                         {(number, "released: held") for number in range(1, 5)})
        calls = self.orcas["mac"].calls
        self.assertEqual({fields["terminal"] for name, fields in calls if name == "stop_worker"},
                         {f"term_old_{number}" for number in range(1, 5)})
        self.assertFalse(any(name in ("send_text", "start_worker", "read_tail") for name, _ in calls))

    def needs_you(self):
        self.tracking.rows[0]["card"] |= {"status": {"name": "In Progress"}, "stage": {"name": "Needs you"}}
        self.open_lease(age=60)
        with open_project(self.project.database) as store:
            self.assertTrue(store.open_question("msg_1", "ctx_old_1"))

    def link(self):
        with open_project(self.project.database) as store:
            op = store.begin_link(1, "msg_1")
            self.assertIsNotNone(op)
            store.settle_hold(1, op, True)

    def test_a_question_linked_needs_you_keeps_its_waiting_asker_until_an_operator_hold_replaces_it(self):
        self.needs_you()
        self.link()
        self.check()
        self.check()
        self.assertEqual([lease.session.dispatch for lease in self.leases()], ["ctx_old_1"])
        self.assertFalse(any(name == "stop_worker" for name, _ in self.orcas["mac"].calls))
        with open_project(self.project.database) as store:
            store.settle_hold(1, store.begin_operator_hold(1), True)
        self.check()
        self.check()
        self.assertEqual(self.leases(), [])

    def test_a_release_queued_before_a_link_never_stops_the_asker_even_after_a_later_check_sees_the_link(self):
        self.needs_you()
        release, entered, go = Loop._release, Event(), Event()

        def queued(loop, *args):
            entered.set()
            go.wait(5)
            return release(loop, *args)

        with patch.object(Loop, "_release", queued):
            self.loop.check(0)
            self.assertTrue(entered.wait(5))
            self.link()
            self.loop.check(0)
            go.set()
            self.jobs.wait(5)
        self.check()
        self.assertEqual([lease.session.dispatch for lease in self.leases()], ["ctx_old_1"])
        with open_project(self.project.database) as store:
            self.assertEqual(store.waiting_dispatches(), {"ctx_old_1"})
        self.assertFalse(any(name == "stop_worker" for name, _ in self.orcas["mac"].calls))
        self.tracking.rows[0]["labels"] = [{"name": "later"}]
        self.check()
        self.check()
        self.assertEqual(self.leases(), [])

    def test_a_label_release_queued_over_a_link_is_dropped_once_the_label_is_removed(self):
        self.needs_you()
        self.link()
        self.tracking.rows[0]["labels"] = [{"name": "later"}]
        release, entered, go = Loop._release, Event(), Event()

        def queued(loop, *args):
            entered.set()
            go.wait(5)
            return release(loop, *args)

        with patch.object(Loop, "_release", queued):
            self.loop.check(0)
            self.assertTrue(entered.wait(5))
            self.tracking.rows[0]["labels"] = []
            go.set()
            self.jobs.wait(5)
        self.assertEqual([lease.session.dispatch for lease in self.leases()], ["ctx_old_1"])
        self.assertFalse(any(name == "stop_worker" for name, _ in self.orcas["mac"].calls))

    def test_a_pending_operator_hold_keeps_the_confirmed_link_until_it_lands(self):
        self.needs_you()
        self.link()
        with open_project(self.project.database) as store:
            operator = store.begin_operator_hold(1)
        self.check()
        self.check()
        self.assertEqual([lease.session.dispatch for lease in self.leases()], ["ctx_old_1"])
        with open_project(self.project.database) as store:
            store.settle_hold(1, operator, True)
        self.check()
        self.check()
        self.assertEqual(self.leases(), [])

    def test_an_operator_hold_cleared_before_admission_stops_nothing(self):
        self.needs_you()
        release, entered, go = Loop._release, Event(), Event()

        def queued(loop, *args):
            entered.set()
            go.wait(5)
            return release(loop, *args)

        with patch.object(Loop, "_release", queued):
            self.loop.check(0)
            self.assertTrue(entered.wait(5))
            self.tracking.rows[0]["card"]["stage"] = {"name": "Coding"}
            go.set()
            self.jobs.wait(5)
        self.assertEqual([lease.session.dispatch for lease in self.leases()], ["ctx_old_1"])

    def test_release_retries_a_failed_stop_and_keeps_the_lease_until_it_can_close(self):
        self.tracking.rows[0]["labels"] = [{"name": "later"}]
        self.open_lease(age=16 * 60)
        self.orcas["mac"].fail_next("stop_worker")
        self.check()
        self.assertEqual(len(self.leases()), 1)
        self.assertEqual(self.check()["actions"][0]["state"], "waiting")
        self.clock.now += 61
        self.check()
        self.assertEqual(self.leases(), [])
        self.assertEqual(self.check()["actions"][0]["state"], "released: held")

    def test_held_ticket_closes_its_advisor_and_worktree_before_releasing_the_coder(self):
        self.tracking.rows[0]["labels"] = [{"name": "later"}]
        self.open_lease(age=60)
        advisor = LeaseSession("advisor-dispatch", "advisor-terminal", "mac", "advisor-account", "claude/opus/medium", "hard")
        with open_project(self.project.database) as store:
            store.open_lease(1, "advisor", repository=REPO, stage="Advising", session=advisor,
                             spawned_by={"dispatch": "ctx_old_1", "terminal": "term_old_1"})
        git(self.dir, "init", "-b", "task/a")
        git(self.dir, "-c", "user.name=Fleet tests", "-c", "user.email=fixture", "commit", "--allow-empty", "-qm", "Head")
        checkout = self.dir / "tickets/1/advisor"
        prepare_checkout(self.dir, checkout, git(self.dir, "rev-parse", "HEAD"))
        pending = checkout.with_name("advisor-start.json")
        pending.write_text('{"commit": "old"}', encoding="utf-8")

        self.orcas["mac"].fail_next("stop_worker")
        self.check()
        self.assertEqual([(lease.role, lease.stage) for lease in self.leases()],
                         [("advisor", "Releasing"), ("coder", "Coding")])
        self.assertTrue(checkout.is_dir())
        self.clock.now += 61
        self.check()
        self.assertEqual([lease.role for lease in self.leases()], ["coder"])
        self.assertTrue(self.leases()[0].spawned[0]["done"])
        self.assertFalse(checkout.exists())
        self.assertFalse(pending.exists())
        self.check()
        self.assertEqual(self.leases(), [])
