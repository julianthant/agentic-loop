from fleet.store import open_project

from .support import ROUTE, LoopCase, row


def working(number=1, **card):
    ticket = row(number, status="In Progress")
    ticket["card"].update(stage={"name": "Coding"}, agent={"text": ROUTE}, **card)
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
        self.assertEqual([self.card(1), self.card(2)], [("Todo", None, None)] * 2)
        self.assertEqual(self.card_records(*results), {1, 2})

    def test_a_needs_you_release_keeps_the_hold_stage_and_clears_the_rest(self):
        self.tracking.rows = [working(1, stage={"name": "Needs you"})]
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

        self.assertEqual(self.card(), ("In Progress", "Coding", ROUTE))
        self.assertNotIn((1, "status", "Todo"), self.tracking.cards)
