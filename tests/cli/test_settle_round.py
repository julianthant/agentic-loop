import json
from dataclasses import replace
from unittest.mock import patch

from fleet.loop.run._receipt import MISMATCH
from fleet.orca import OrcaError
from fleet.store import open_project
from fleet.store.events import ProjectEvents
from tests.cli.controls_support import REPO, ControlsCase

HEAD, OTHER = "a" * 40, "b" * 40
ARGS = ("settle-round", "7", "--reason", "Delivered by batch #30")


class SettleRoundTest(ControlsCase):
    def setUp(self):
        super().setUp()
        self.assertEqual(self.fleet("start", "7")[0], 0)
        [coder] = self.leases()
        self.session = coder.session
        with open_project(self.database) as store:
            store.complete_round(REPO, 7, dispatch=coder.session.dispatch, terminal=coder.session.terminal,
                                 branch="task/a", worktree="/saved", pushed=HEAD)
            store.hold_round(store.ticket_round(REPO, 7), MISMATCH)
        self.pull = {"number": 16, "state": "MERGED", "base": {"ref": "main"},
                     "head": {"ref": "task/batch", "sha": OTHER, "repo": {"full_name": REPO}}}
        self.tracking.pull_requests["16"] = self.pull
        self.ticket = self.tracking.rows[0]
        self.ticket.update(state="closed", pull_request=self.pull)
        self.remove = self.enterContext(patch("fleet.finish.owned.remove_one"))

    def round(self):
        with open_project(self.database) as store:
            return store.ticket_round(REPO, 7)

    def owned(self):
        with open_project(self.database) as store:
            return store.owned(7)

    def settled_events(self):
        return [event["text"] for event in ProjectEvents(self.database, REPO).page() if "settled" in event["text"]]

    def assert_refused(self, message):
        before, resources = self.round(), self.owned()
        code, _, error = self.fleet(*ARGS)
        self.assertEqual(code, 1)
        self.assertIn(message, error)
        self.assertEqual((self.round(), self.owned()), (before, resources))
        self.remove.assert_not_called()
        self.assertEqual(self.settled_events(), [])

    def test_settling_removes_the_round_cleans_once_and_records_the_reason(self):
        expected = [row.identity for row in self.owned()]
        code, out, error = self.fleet(*ARGS)
        self.assertEqual((code, error), (0, ""))
        result = json.loads(out)
        self.assertEqual((result["issue"], result["pull"], result["kept"]), (7, 16, []))
        self.assertIsNone(self.round())
        self.assertEqual(self.owned(), [])
        self.assertCountEqual([call.args[2].identity for call in self.remove.call_args_list], expected)
        for call in self.remove.call_args_list:
            self.assertEqual(call.args[-2:], ("task/a", HEAD))
        self.assertEqual(self.ticket["card"]["status"]["name"], "Done")
        self.assertEqual(self.settled_events(), ["by hand: settled PR #16: Delivered by batch #30"])
        calls = self.remove.call_count
        code, _, error = self.fleet(*ARGS)
        self.assertEqual(code, 1)
        self.assertIn("no round", error)
        self.assertEqual(self.remove.call_count, calls)
        self.assertEqual(len(self.settled_events()), 1)

    def test_failed_cleanup_settles_and_reports_what_it_kept(self):
        self.remove.side_effect = OrcaError("host did not answer")
        code, out, _ = self.fleet(*ARGS)
        self.assertEqual(code, 0)
        result = json.loads(out)
        self.assertIn("worktree /saved", result["kept"])
        self.assertTrue(any("host did not answer" in line for line in result["cleanup"]))
        self.assertIsNone(self.round())
        [proof] = [row for row in self.owned() if row.kind == "pr"]
        self.assertEqual((proof.identity, proof.detail, proof.head), ("16", "task/a", HEAD))

    def test_a_merge_in_another_repository_settles_without_claiming_a_local_pull(self):
        self.tracking.pull_requests.clear()
        self.ticket["pull_request"] = self.pull | {"repository": {"nameWithOwner": "example-org/other"}}
        code, out, error = self.fleet(*ARGS)
        self.assertEqual((code, error), (0, ""))
        self.assertIsNone(self.round())
        self.assertIn("worktree /saved", json.loads(out)["kept"])
        self.assertEqual([row for row in self.owned() if row.kind == "pr"], [])
        self.remove.assert_not_called()

    def test_an_open_issue_is_refused(self):
        self.ticket["state"] = "open"
        self.assert_refused("#7 is not closed")

    def test_a_round_without_the_mismatch_is_refused(self):
        for blocked in (None, "Waiting on: operator"):
            with self.subTest(blocked=blocked):
                with open_project(self.database) as store, store._connection as connection:
                    connection.execute("UPDATE tickets SET blocked = ?", (blocked,))
                self.assert_refused("is not held for a pull request that merged on a different head or base")

    def test_an_open_or_missing_pull_request_is_refused(self):
        self.pull.update(state="open", head={"ref": "task/a", "sha": HEAD, "repo": {"full_name": REPO}})
        self.assert_refused("PR #16 is open")
        self.tracking.pull_requests.clear()
        self.ticket["pull_request"] = None
        self.assert_refused("no merged pull request")

    def test_a_leased_round_is_refused(self):
        with open_project(self.database) as store:
            store.open_lease(7, "reviewer", repository=REPO, stage="Reviewing",
                             session=replace(self.session, dispatch="review-dispatch", terminal="review-pane"))
        self.assert_refused("still has a session")

    def test_a_worker_cannot_settle_a_round(self):
        for role in ("coder", "reviewer"):
            with self.subTest(role=role), patch.dict("os.environ", {"FLEET_ROLE": role}):
                self.assert_refused("this control is for the orchestrator")
