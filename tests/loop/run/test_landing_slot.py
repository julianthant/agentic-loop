from types import SimpleNamespace
from unittest.mock import patch

from fleet.store import open_project

from .support import REPO, row
from .test_landing import LandingCase
from .test_rounds import BRANCH, run

COLUMNS = ("repository, issue, state, head_sha, branch, worktree, ci_rounds, tier, updated_at, host, dispatch, "
           "terminal, blocked")


class LandingSlotTest(LandingCase):
    def other_round(self, state):
        self.tracking.rows.append(row(2, status="In Progress", body="Tier: normal\nKind: backend\nBranch: `task/b`"))
        with open_project(self.project.database) as store, store._connection as db:
            db.execute(f"INSERT INTO tickets ({COLUMNS}) VALUES (?, 2, ?, ?, 'task/b', '/gone', 0, 'normal', 1, 'gone', "
                       "'ctx-2', 'term-2', NULL)", (REPO, state, "2" * 40))

    def slot(self):
        with open_project(self.project.database) as store:
            return store.landing_slot()

    def hold_other(self):
        self.other_round("push")
        with open_project(self.project.database) as store:
            self.assertTrue(store.take_landing_slot(store.ticket_round(REPO, 2)))

    def merge_other(self):
        self.command("switch", "main")
        base = self.commit_file("other.txt", "other ticket\n")
        self.command("push", "origin", "main")
        self.command("switch", BRANCH)
        with open_project(self.project.database) as store:
            store.forget_ticket_round(REPO, 2)
        return base

    def own(self, decisions):
        return [decision for decision in decisions if decision["issue"] == 1]

    def test_push_waits_while_another_ticket_holds_the_slot(self):
        self.hold_other()
        self.review_push()
        self.check()
        self.assertEqual((self.ticket().state, self.ticket().landing_base), ("push", None))
        self.assertEqual(self.remote_sha(), self.reviewed)
        self.assertEqual(self.slot(), [(REPO, 2, True), (REPO, 1, False)])
        self.clock.now += 16 * 60
        self.assertEqual(self.own(self.check()["decisions"]), [])
        self.assertEqual(self.ticket().state, "push")

    def test_several_tickets_land_in_turn_without_the_base_moving_under_a_landing(self):
        self.draft("CLEAN")
        self.hold_other()
        self.review_push()
        self.check()
        self.assertEqual(self.remote_sha(), self.reviewed)
        base = self.merge_other()
        self.check()
        self.assertEqual((self.ticket().state, self.ticket().landing_base), ("landing", base))
        self.assertEqual(self.slot(), [(REPO, 1, True)])
        self.check()
        merged_head = self.remote_sha()
        self.command("merge-base", "--is-ancestor", base, merged_head)
        self.runs(run(merged_head, conclusion="success", number=102))
        with patch("fleet.github.landing.gh", return_value=SimpleNamespace(returncode=0, stdout=b"[]", stderr=b"")) as gh:
            self.check()
        self.assertEqual([call.args[0][1] for call in gh.call_args_list], ["checks", "ready", "merge"])
        self.assertEqual(gh.call_args.args[0][-2:], ["--match-head-commit", merged_head])
        self.assertEqual((self.ticket().state, self.ticket().landing_base), ("landing", base))
        self.assertEqual(self.slot(), [(REPO, 1, True)])

    def test_a_held_holder_gives_up_the_slot(self):
        self.approve()
        self.assertEqual((self.ticket().state, self.slot()), ("landing", [(REPO, 1, True)]))
        self.tracking.rows[0]["labels"] = [{"name": "later"}]
        self.check()
        self.assertEqual(self.slot(), [])

    def test_a_landing_already_in_progress_is_not_a_holder(self):
        self.other_round("landing")
        self.review_push()
        self.check()
        self.assertEqual(self.ticket().state, "landing")
        self.assertEqual(self.slot(), [(REPO, 1, True)])
