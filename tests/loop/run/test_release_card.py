from dataclasses import replace

from fleet.loop.run._receipt import MISMATCH
from fleet.loop.run.inputs import TrackingError
from fleet.store import open_project

from .support import REPO, ROUTE, LoopCase, row


def working(number=1, stage="Coding"):
    ticket = row(number, status="In Progress")
    ticket["card"].update(stage={"name": stage}, agent={"text": ROUTE})
    return ticket


class LoopReleaseCardTest(LoopCase):
    def card(self, number=1):
        card = next(ticket for ticket in self.tracking.rows if ticket["number"] == number)["card"]
        return tuple((card.get(field) or {}).get(key) for field, key in
                     (("status", "name"), ("stage", "name"), ("agent", "text")))

    def card_records(self, *results):
        return {action["issue"] for result in results for action in result["actions"] if action["kind"] == "card"}

    def test_a_loop_release_of_a_held_or_non_work_lease_requeues_its_card(self):
        held, feature = working(1), working(2)
        held["labels"] = [{"name": "later"}]
        feature["type"] = {"name": "Feature"}
        self.tracking.rows = [held, feature]
        for number in (1, 2):
            self.open_lease(issue=number, age=60)

        results = [self.check(), self.check()]

        self.assertEqual(self.leases(), [])
        self.assertEqual([self.card(1), self.card(2)], [("Held", None, None), ("Todo", None, None)])
        self.assertEqual(self.card_records(*results), {1, 2})

    def test_a_needs_you_release_keeps_the_hold_stage_and_clears_the_rest(self):
        self.tracking.rows = [working(1, stage="Needs you")]
        self.open_lease(age=60)

        self.check()
        self.check()

        self.assertEqual(self.leases(), [])
        self.assertEqual(self.card(), ("Todo", "Needs you", None))
        self.assertNotIn((1, "stage", None), self.tracking.cards)

    def test_an_in_progress_card_with_no_lease_and_no_round_is_requeued_on_the_next_check(self):
        self.tracking.rows = [working(1)]
        with open_project(self.project.database) as store:
            self.assertIsNone(store.ticket_round(self.project.repository, 1))

        result = self.check()

        self.assertEqual(self.card(), ("Todo", None, None))
        self.assertEqual(self.tracking.cards[-1], (1, "status", "Todo"))
        self.assertIn(1, self.card_records(result))

    def test_an_in_progress_card_with_a_live_lease_is_left_alone(self):
        self.tracking.rows = [working(1)]
        self.open_lease(age=60)

        self.check()

        self.assertEqual(self.card(), ("Active", "Coding", ROUTE))
        self.assertNotIn((1, "status", "Todo"), self.tracking.cards)

    def coding_round(self, head="a" * 40):
        self.open_lease(age=60)
        [lease] = self.leases()
        with open_project(self.project.database) as store:
            store.complete_round(REPO, 1, dispatch=lease.session.dispatch, terminal=lease.session.terminal,
                                 branch="task/a", worktree="/saved", pushed=head)
            store.settle_round_ci(store.ticket_round(REPO, 1), "ci_failed", notes="failed job")
            store.open_round_lease(store.ticket_round(REPO, 1),
                                   replace(lease.session, dispatch="retry", terminal="retry-pane"),
                                   managed=False, base=head)

    def round(self):
        with open_project(self.project.database) as store:
            return store.ticket_round(REPO, 1)

    def fail_status_once(self, status):
        write, failed = self.tracking.write_card, []

        def flaky(repo, number, field, value):
            if (field, value) == ("status", status) and not failed:
                failed.append(number)
                raise TrackingError("tracking API unavailable")
            write(repo, number, field, value)

        self.tracking.write_card = flaky
        return failed

    def test_a_held_ticket_with_a_round_gets_its_card_requeued_after_a_failed_status_write(self):
        ticket = working(1)
        ticket["labels"] = [{"name": "later"}]
        self.tracking.rows = [ticket]
        self.coding_round()
        failed = self.fail_status_once("Held")

        first = self.check()
        second = self.check()

        self.assertEqual((failed, self.leases()), ([1], []))
        self.assertIn(("release", "released: held"),
                      {(action["kind"], action["state"]) for action in first["actions"] + second["actions"]})
        self.check()
        self.assertEqual(self.card(), ("Held", None, None))
        self.assertEqual(self.round().state, "coding")

    def test_a_closed_issue_gets_its_card_requeued_after_a_failed_status_write(self):
        ticket = working(1)
        ticket["state"] = "closed"
        self.tracking.rows = [ticket]
        self.open_lease(age=60)
        failed = self.fail_status_once("Done")

        self.check()

        self.assertEqual((failed, self.leases(), self.card()[0]), ([1], [], "In Progress"))
        self.clock.now += 61
        self.check()
        self.assertEqual(self.card(), ("Done", None, None))

    def test_a_closed_issue_whose_pr_merged_on_another_head_requeues_its_card_and_keeps_the_round_held(self):
        ticket = working(1)
        self.tracking.rows = [ticket]
        self.coding_round()
        pull = {"number": 2, "state": "MERGED", "merged_at": "2026-01-01T00:00:00Z", "base": {"ref": "main"},
                "head": {"ref": "task/a", "sha": "b" * 40, "repo": {"full_name": REPO}}}
        self.tracking.pull_requests["2"] = pull
        ticket.update(state="closed", pull_request=pull)

        self.check()
        self.check()

        self.assertEqual(self.leases(), [])
        self.assertEqual(self.card(), ("Done", None, None))
        self.assertEqual(self.round().blocked, MISMATCH)
        self.assertNotIn((1, "status", "Todo"), self.tracking.cards)

    def test_a_mismatched_merge_whose_done_write_keeps_failing_retries_only_from_the_idle_scan_backoff(self):
        ticket = working(1)
        self.tracking.rows = [ticket]
        self.coding_round()
        pull = {"number": 2, "state": "MERGED", "merged_at": "2026-01-01T00:00:00Z", "base": {"ref": "main"},
                "head": {"ref": "task/a", "sha": "b" * 40, "repo": {"full_name": REPO}}}
        self.tracking.pull_requests["2"] = pull
        ticket.update(state="closed", pull_request=pull)
        write, attempts = self.tracking.write_card, []

        def failing(repo, number, field, value):
            if (field, value) == ("status", "Done"):
                attempts.append(number)
                raise TrackingError("tracking API unavailable")
            write(repo, number, field, value)

        self.tracking.write_card = failing
        counts = []
        for advance in (0, 0, 0, 61):
            self.clock.now += advance
            self.check()
            counts.append(len(attempts))

        self.assertEqual(counts, [1, 2, 2, 3])
        self.assertEqual(self.leases(), [])
        self.assertEqual(self.round().blocked, MISMATCH)
        self.assertNotIn((1, "status", "Done"), self.tracking.cards)
