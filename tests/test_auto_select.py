from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from fleet.auto_select import auto_selection
from fleet.execution import digest
from fleet.loop.run.ticket_groups import attach_plans
from fleet.store import execution, open_project
from fleet.ticket_plan import identity
from tests.test_ticket_plan import REPO, feature, issue, link

CLEAR = {"status": "clear", "findings": []}


def plan_rows(*rows):
    issues = {row["number"]: {"contract": CLEAR} | row for row in rows}
    attach_plans(REPO, issues)
    return list(issues.values())


def fingerprint(rows, leader):
    return digest(identity(next(row for row in rows if row["number"] == leader)["fleet_ticket"]))


def group(*numbers, batch="verify"):
    parent = feature() | {"sub_issues": [link(number) for number in numbers]}
    return plan_rows(parent, *(issue(number, f"[Auth] Step {number}", batch=batch) for number in numbers))


class AutoSelectionTest(TestCase):
    def test_the_first_pass_records_every_ticket_without_selecting(self):
        rows = plan_rows(feature(), issue(11, "[Auth] Add column"), issue(12, "[Auth] Add field"))
        changes, sighted = auto_selection(rows, (4, "running", {}), None)
        self.assertEqual(changes, [])
        self.assertEqual(sighted, {11: (11, fingerprint(rows, 11)), 12: (12, fingerprint(rows, 12))})

    def test_a_new_valid_ticket_is_selected_after_the_prioritised_ones(self):
        rows = plan_rows(feature(), issue(11, "[Auth] Add column"), issue(12, "[Auth] Add field"))
        old = (11, fingerprint(rows, 11))
        changes, sighted = auto_selection(rows, (4, "running", {11: (old[1], True, 5)}), {11: old})
        self.assertEqual(changes, [(12, fingerprint(rows, 12), True, 0)])
        self.assertEqual(sighted, {11: old, 12: (12, fingerprint(rows, 12))})

    def test_a_blocked_ticket_is_selected_so_it_starts_when_its_blocker_closes(self):
        rows = plan_rows(feature(), issue(11, "[Auth] Add column", blocked_by=[link(4)]))
        self.assertEqual(auto_selection(rows, (1, "running", {}), {})[0], [(11, fingerprint(rows, 11), True, 0)])

    def test_paused_and_stopped_projects_select_and_record_nothing(self):
        rows = plan_rows(feature(), issue(11, "[Auth] Add column"))
        for mode in ("paused", "stopped"):
            with self.subTest(mode=mode):
                self.assertEqual(auto_selection(rows, (1, mode, {}), {}), ([], {}))

    def test_held_invalid_and_unready_tickets_wait_until_they_qualify(self):
        cases = {"later": {"labels": [{"name": "later"}]}, "held": {"labels": [{"name": "held"}]},
                 "held and blocked": {"labels": [{"name": "later"}], "blocked_by": [link(4)]},
                 "contract review": {"contract": {"status": "review", "findings": [{"scope": "active"}]}},
                 "contract inconclusive": {"contract": {"status": "inconclusive", "findings": []}},
                 "no contract": {"contract": None}, "stale dependencies": {"blocked_by": None},
                 "card not todo": {"card": {"status": {"name": "Waiting"}}},
                 "not a task": {"type": {"name": "Feature"}, "sub_issues": [link(30)]}}
        for name, change in cases.items():
            with self.subTest(name=name):
                rows = plan_rows(feature(), issue(11, "[Auth] Add column") | change)
                self.assertEqual(auto_selection(rows, (1, "running", {}), {}), ([], {}))
        rows = plan_rows(feature(), issue(11, "[Auth] Add column"))
        self.assertEqual(auto_selection(rows, (1, "running", {}), {})[0], [(11, fingerprint(rows, 11), True, 0)])

    def test_a_ticket_already_seen_keeps_the_operator_choice(self):
        rows = plan_rows(feature(), issue(11, "[Auth] Add column"))
        seen = {11: (11, fingerprint(rows, 11))}
        for choices in ({}, {11: (fingerprint(rows, 11), False, 0)}, {11: ("old", True, 2)}):
            with self.subTest(choices=choices):
                self.assertEqual(auto_selection(rows, (2, "running", choices), seen), ([], seen))

    def test_a_new_child_joins_its_selected_group(self):
        before = group(11, 12)
        old = fingerprint(before, 11)
        seen = {11: (11, old), 12: (11, old)}
        after = group(11, 12, 13)
        new = fingerprint(after, 11)
        changes, sighted = auto_selection(after, (3, "running", {11: (old, True, 4)}), seen)
        self.assertEqual(changes, [(11, new, True, 4)])
        self.assertEqual(sighted, {11: (11, new), 12: (11, new), 13: (11, new)})

    def test_a_new_child_of_an_unselected_or_changed_group_stays_unselected(self):
        before = group(11, 12)
        old = fingerprint(before, 11)
        seen = {11: (11, old), 12: (11, old)}
        after = group(11, 12, 13)
        new = fingerprint(after, 11)
        for choices in ({}, {11: (old, False, 0)}, {11: ("edited", True, 0)}):
            with self.subTest(choices=choices):
                self.assertEqual(auto_selection(after, (3, "running", choices), seen),
                                 ([], {11: (11, new), 12: (11, new), 13: (11, new)}))

    def test_turned_off_records_tickets_so_turning_it_on_selects_only_later_ones(self):
        rows = plan_rows(feature(), issue(11, "[Auth] Add column"))
        changes, sighted = auto_selection(rows, (1, "running", {}), {}, enabled=False)
        self.assertEqual((changes, sighted), ([], {11: (11, fingerprint(rows, 11))}))
        self.assertEqual(auto_selection(rows, (1, "running", {}), sighted), ([], sighted))

    def test_repeating_a_pass_after_its_write_changes_nothing(self):
        rows = plan_rows(feature(), issue(11, "[Auth] Add column"))
        changes, sighted = auto_selection(rows, (1, "running", {}), {})
        choices = {leader: (key, selected, priority) for leader, key, selected, priority in changes}
        self.assertEqual(auto_selection(rows, (2, "running", choices), sighted), ([], sighted))


class SightingStoreTest(TestCase):
    def test_sightings_start_unrecorded_and_selections_follow_the_revision(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        with open_project(root / "project.sqlite3") as store:
            self.assertIsNone(execution.sightings(store))
            self.assertTrue(execution.record_sightings(store, 0, [], {}))
            self.assertEqual(execution.sightings(store), {})
            self.assertEqual(execution.state(store), (0, "paused"))
            self.assertTrue(execution.update(store, 0, "running", []))
            self.assertFalse(execution.record_sightings(store, 0, [(11, "key", True, 0)], {11: (11, "key")}))
            self.assertEqual(execution.sightings(store), {})
            self.assertTrue(execution.record_sightings(store, 1, [(11, "key", True, 0)], {11: (11, "key")}))
            self.assertEqual(execution.snapshot(store), (2, "running", {11: ("key", True, 0)}))
            self.assertEqual(execution.sightings(store), {11: (11, "key")})
            self.assertTrue(execution.record_sightings(store, 2, [], {11: (11, "next")}))
            self.assertEqual(execution.state(store), (2, "running"))
            self.assertEqual(execution.sightings(store), {11: (11, "next")})
