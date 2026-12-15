import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from fleet.store import StoreError, open_project
from tests.store.test_landing_slot import REPO, COLUMNS

MEMBERS = [{"issue": i, "head": str(i) * 40, "pull": i + 10} for i in (3, 1, 2)]


class LandingBatchTest(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "project.db"

    def test_reopen_preserves_the_cut_and_rejects_stale_results(self):
        with open_project(self.path) as store, open_project(self.path) as peer:
            batch = store.start_batch(REPO, "a" * 40, MEMBERS, "cut-1")
            self.assertEqual(peer.start_batch(REPO, "a" * 40, MEMBERS, "cut-1"), batch)
            self.assertIsNone(peer.start_batch(REPO, "a" * 40, MEMBERS[::-1], "cut-1"))
            self.assertIsNone(peer.start_batch(REPO, "a" * 40, MEMBERS, "cut-2"))
            build = peer.update_batch(batch, stage="building", operation="build-1",
                                      branch="batch/1", attempt=1)
            self.assertIsNone(store.update_batch(batch, stage="failed"))
            self.assertIsNone(store.update_batch(dict(build, operation="other"), stage="failed"))
            self.assertIsNone(store.update_batch(dict(build, attempt=2), stage="failed"))
            checking = store.update_batch(build, stage="checking", operation="check-1",
                                          built_head="b" * 40, pull=42, run=123,
                                          checks={"ci": "red"}, receipts={"push": "b" * 40},
                                          pending_halves=[[3, 1], [2]], blockers=["ci"])
        with open_project(self.path) as store:
            self.assertEqual(store.landing_batch(), checking)
            self.assertEqual(checking["members"], MEMBERS)
            self.assertEqual(checking["base"], "a" * 40)
            self.assertEqual(checking["generation"], 1)
            self.assertEqual(checking["pending_halves"], [[3, 1], [2]])
            self.assertEqual(checking["receipts"], {"push": "b" * 40})
            with self.assertRaises(ValueError):
                store.update_batch(checking, members=MEMBERS[::-1])
            self.assertFalse(store.finish_batch(build))
            self.assertTrue(store.finish_batch(checking))
            self.assertIsNone(store.landing_batch())
            self.assertIsNone(store.start_batch(REPO, "a" * 40, MEMBERS, "cut-1"))
            next_batch = store.start_batch(REPO, "c" * 40, MEMBERS[:2], "cut-2")
            self.assertEqual(next_batch["generation"], 2)
            self.assertIsNone(store.update_batch(checking, stage="merged"))
            self.assertFalse(store.finish_batch(checking))
            self.assertEqual(store.landing_batch(1), checking)
            self.assertEqual(store.landing_batch(), next_batch)

    def test_plain_release_preserves_published_generation_with_structured_pull(self):
        with open_project(self.path) as store:
            batch = store.start_batch(REPO, "a" * 40, MEMBERS, "cut")
            saved = store.update_batch(batch, stage="checking", branch="batch/1", built_head="b" * 40,
                                       pull={"number": 42, "node": "PR_42"}, receipts={"push": "b" * 40, "open": 42})
            self.assertTrue(store.finish_batch(saved))
            self.assertEqual(store.landing_batch(saved["generation"]), saved)

    def test_rebuild_records_cleanup_for_numeric_pull(self):
        with open_project(self.path) as store:
            batch = store.start_batch(REPO, "a" * 40, MEMBERS, "cut")
            saved = store.update_batch(batch, stage="checking", branch="batch/1", built_head="b" * 40,
                                       pull=42, receipts={"push": "b" * 40})
            store.rebuild_batch(saved, "c" * 40, "next")
            retired = store.landing_batch(saved["generation"])
            self.assertEqual(retired["receipts"]["cleanup"], {"branch": "batch/1", "head": "b" * 40, "pull": 42})
            self.assertEqual(store.landing_batch()["base"], "c" * 40)

    def test_next_half_replaces_the_generation_in_one_step_and_keeps_the_rest(self):
        left, *rest = [[member] for member in MEMBERS]
        with open_project(self.path) as store:
            batch = store.start_batch(REPO, "a" * 40, left, "cut")
            saved = store.update_batch(batch, stage="returned", pending_halves=rest)
            with self.assertRaises(StoreError):
                store.next_half(saved, "b" * 40, rest[0], rest[1:], "cut")
            self.assertEqual(store.landing_batch(), saved)
            self.assertTrue(store.next_half(saved, "b" * 40, rest[0], rest[1:], "next"))
            self.assertFalse(store.next_half(saved, "b" * 40, rest[0], rest[1:], "stale"))
        with open_project(self.path) as store:
            current = store.landing_batch()
            self.assertEqual((current["base"], current["members"], current["pending_halves"]), ("b" * 40, rest[0], rest[1:]))
            self.assertTrue(store.next_half(current, None, [], [], "end"))
            self.assertEqual(store.landing_slot(), [])

    def test_the_cut_pins_its_workflow(self):
        with open_project(self.path) as store:
            batch = store.start_batch(REPO, "a" * 40, MEMBERS, "cut", workflow="batch.yml")
            self.assertEqual(batch["workflow"], "batch.yml")
            self.assertIsNone(store.start_batch(REPO, "a" * 40, MEMBERS, "cut", workflow="other.yml"))
            with self.assertRaises(ValueError):
                store.update_batch(batch, workflow="other.yml")
        with open_project(self.path) as store:
            self.assertEqual(store.landing_batch(), batch)

    def test_upgrade_preserves_serial_owner_and_batch_excludes_serial_and_force(self):
        with open_project(self.path) as store, store._connection as db:
            db.execute(f"INSERT INTO tickets ({COLUMNS}) VALUES (?, 1, 'push', ?, 'task/1', '/w', "
                       "0, 'normal', 1, 'mac', 'd', 't', NULL)", (REPO, "1" * 40))
            db.commit()
            current = store.ticket_round(REPO, 1)
            self.assertTrue(store.take_landing_slot(current))
            db.execute("DROP TABLE IF EXISTS landing_batches")
        with open_project(self.path) as store:
            self.assertIsNone(store.start_batch(REPO, "a" * 40, MEMBERS, "cut"))
            self.assertEqual(store.landing_slot(), [(REPO, 1, True)])
            store.release_landing_slot(REPO, 1)
            batch = store.start_batch(REPO, "a" * 40, MEMBERS, "cut")
            self.assertFalse(store.take_landing_slot(current))
            with self.assertRaisesRegex(RuntimeError, "landing slot"):
                store.take_force_slot(current)
            store.release_landing_slot(REPO, 1)
            self.assertEqual(store.landing_batch(), batch)
            self.assertTrue(store.finish_batch(batch))
            self.assertTrue(store.take_landing_slot(current))

    def test_invalid_cuts_leave_slot_free(self):
        with open_project(self.path) as store:
            for members in ([], MEMBERS * 2, [{"issue": 1}], [{"issue": 1, "head": "short"}]):
                with self.subTest(members=members), self.assertRaises(ValueError):
                    store.start_batch(REPO, "a" * 40, members, "cut")
            shared = [MEMBERS[0], dict(MEMBERS[1], head=MEMBERS[0]["head"])]
            self.assertIsNone(store.start_batch(REPO, "a" * 40, shared, "cut"))
            self.assertEqual(store.landing_slot(), [])

    def test_mixed_cut_preserves_queue_order_and_consumes_only_the_reserved_pins(self):
        with open_project(self.path, clock=lambda: 10) as store:
            for number in (22, 21):
                pin = dict(repository=REPO, issue=None, kind="operator", branch=f"task/extra-{number}",
                           pull=number, head=str(number) * 20)
                self.assertTrue(store.adopt_pull(pin, disarm=False))
            first, second = store.batch_pulls(REPO)
            ticket = dict(MEMBERS[0], ready_at=9)
            self.assertIsNone(store.start_batch(REPO, "b" * 40, [ticket, second, first], "cut"))
            self.assertIsNone(store.start_batch(REPO, "b" * 40, [first, ticket], "cut"))
            self.assertIsNone(store.start_batch(REPO, "b" * 40, [dict(first, head="a" * 40)], "cut"))
            batch = store.start_batch(REPO, "b" * 40, [ticket, first], "cut")
        with open_project(self.path) as store:
            self.assertEqual(store.landing_batch(), batch)
            self.assertEqual(store.batch_pulls(REPO), [second])
            self.assertEqual(store.batch_pulls(REPO, batch["generation"]), [first])
            self.assertEqual(store.start_batch(REPO, "b" * 40, [ticket, first], "cut"), batch)

    def test_split_returns_base_conflicts_and_recuts_the_clean_members_once(self):
        with open_project(self.path, clock=lambda: 10) as store, store._connection as db:
            for member in MEMBERS:
                issue = member["issue"]
                db.execute(f"INSERT INTO tickets ({COLUMNS}) VALUES (?, ?, 'push', ?, ?, '/w', "
                           "0, 'normal', 1, 'mac', 'd', 't', NULL)", (REPO, issue, member["head"], f"task/{issue}"))
                db.commit()
                store.record_owned(issue, "pr", "", str(member["pull"]))
                store.record_owned(issue, "remote_branch", "", f"task/{issue}")
            for number in (21, 23):
                store.adopt_pull(dict(repository=REPO, issue=None, kind="operator", branch=f"task/extra-{number}",
                                      pull=number, head=str(number) * 20), disarm=False)
        with open_project(self.path) as store:
            first, second = store.batch_pulls(REPO)
            members = [dict(member, ready_at=1) for member in MEMBERS] + [first, second]
            batch = store.start_batch(REPO, "b" * 40, members, "cut", workflow="batch.yml")
            states = [store.ticket_round(REPO, member["issue"]) for member in MEMBERS]
            conflicts = [{"issue": 1, "head": "1" * 40}, {"issue": None, "head": second["head"]}]
            split = dict(conflicts=conflicts, notes={1: "Merge base"}, failures={}, request="next")
            changed = [states[0], replace(states[1], head_sha="9" * 40), states[2]]
            self.assertFalse(store.split_batch(batch, changed, **split))
            self.assertEqual(store.landing_batch(), batch)
            self.assertEqual(store.ticket_round(REPO, 1), states[1])
            with patch.object(store, "start_batch", side_effect=OSError), self.assertRaises(OSError):
                store.split_batch(batch, states, **split)
            self.assertEqual(store.landing_batch(), batch)
            self.assertEqual(store.ticket_round(REPO, 1), states[1])
            self.assertTrue(store.split_batch(batch, states, **split))
            self.assertFalse(store.split_batch(batch, states, **split))
        with open_project(self.path) as store:
            active = store.landing_batch()
            self.assertEqual((active["generation"], active["stage"], active["base"], active["workflow"]),
                             (batch["generation"] + 1, "reserved", "b" * 40, "batch.yml"))
            self.assertEqual(active["members"], [members[0], members[2], first])
            self.assertEqual(active["receipts"], {"conflicts": conflicts})
            self.assertEqual(store.batch_pulls(REPO), [second])
            self.assertEqual(store.batch_pulls(REPO, active["generation"]), [first])
            returned = store.ticket_round(REPO, 1)
            self.assertEqual((returned.state, returned.landing_base, returned.reviewed_sha, returned.ci_rounds),
                             ("landing_retry", "b" * 40, "1" * 40, 1))
            self.assertEqual([store.ticket_round(REPO, issue) for issue in (3, 2)], [states[0], states[2]])
            self.assertEqual(store.landing_batch(batch["generation"])["stage"], "split")
