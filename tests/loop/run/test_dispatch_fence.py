import os
from dataclasses import replace
from unittest.mock import patch

from fleet.cli import main
from fleet.cli.verdict import deliver
from fleet.orca.worker_environment import lease_environment, write_environment
from fleet.store import LeaseNotFound, custody, open_project
from fleet.tracking.api.leases import apply_lease

from .support import REPO, LoopCase


class DispatchFenceTest(LoopCase):
    def setUp(self):
        super().setUp()
        self.open_lease(age=1)
        self.session = self.leases()[0].session
        self.owner = dict(dispatch=self.session.dispatch, terminal=self.session.terminal)
        self.store = self.enterContext(open_project(self.project.database))
        self.store.delete_lease(1, "coder", session=self.session)

    def test_missing_claim_refuses_each_worker_command(self):
        for action, extra in (("update", {}), ("stage", {"stage": "Coding"}),
                              ("ask", {"question": "ask:orphan"}),
                              ("done", {"branch": "task/1", "worktree": "/w", "blocked": "blocked"}),
                              ("verdict", {"verdict": "FIX", "findings": "finding", "log": None})):
            role = "reviewer" if action == "verdict" else "coder"
            with self.subTest(action=action), self.assertRaisesRegex(LeaseNotFound, "lease"):
                apply_lease(self.store, REPO, 1, role, action, self.owner | extra)
        for command in (custody.take, custody.started, custody.release):
            with self.subTest(command=command), self.assertRaisesRegex(LeaseNotFound, "lease"):
                command(self.store, "device", 1, **self.owner)

    def test_a_reviewer_without_a_lease_can_only_request_its_receipt(self):
        with (patch("fleet.cli.verdict.decision_issue", return_value={"leases": []}),
              patch("fleet.cli.verdict.api", return_value={"url": "https://github.test/c/1"}) as api):
            self.assertEqual(deliver(REPO, 1, "PUSH", "edited", self.owner), 0)
        api.assert_called_once_with("leases", {"action": "verdict_receipt", "role": "reviewer", **self.owner},
                                    repo=REPO, number=1)

    def test_stale_advisor_snapshot_cannot_publish_a_diagnosis(self):
        issue = {"leases": [{"role": "advisor", "session": self.owner, "stage": "Advising"}],
                 "comments": [{"author_association": "OWNER", "body": "Escalation 1: stuck"}]}
        with (patch.dict(os.environ, {"FLEET_DB": str(self.project.database)}),
              patch("fleet.cli.verdict.decision_issue", return_value=issue),
              patch("fleet.cli.verdict.GitHub") as github, self.assertRaises(LeaseNotFound)):
            deliver(REPO, 1, "DIAGNOSIS", "cause", self.owner, round_no=1)
        github.assert_not_called()

    def test_expired_binding_cannot_be_shown_or_exported(self):
        values = lease_environment(REPO, 1, "coder", self.project.database)
        write_environment(self.accounts, self.session.terminal, values | {"FLEET_DISPATCH_ID": self.session.dispatch})
        with (patch.dict(os.environ, {"FLEET_CONFIG_DIR": str(self.accounts.path.parent)}, clear=True),
              patch("fleet.cli.lease.local_store", return_value=self.accounts)):
            self.assertEqual(main(["lease", "show", self.session.terminal]), 1)
            os.environ["ORCA_TERMINAL_HANDLE"] = self.session.terminal
            self.assertEqual(main(["lease", "update"]), 1)
            self.assertNotIn("FLEET_DISPATCH_ID", os.environ)

    def test_empty_remote_response_does_not_authorize_environment_access(self):
        values = lease_environment(REPO, 1, "coder", self.project.database, remote_worktree="/w")
        write_environment(self.accounts, self.session.terminal, values | {"FLEET_DISPATCH_ID": self.session.dispatch})
        with (patch("fleet.cli.lease.local_store", return_value=self.accounts),
              patch("fleet.cli.track.api", return_value={}), patch("builtins.print") as output):
            self.assertEqual(main(["lease", "show", self.session.terminal]), 1)
            self.assertNotIn(self.session.dispatch, str(output.call_args_list))

    def test_start_can_reserve_without_a_prior_dispatch(self):
        self.store.open_lease(1, "coder", repository=REPO, session=self.session, stage="Coding")
        self.assertEqual(self.leases()[0].session, self.session)

    def test_handoff_can_receive_a_new_dispatch(self):
        self.store.open_lease(1, "coder", repository=REPO, session=self.session, stage="Coding")
        successor = replace(self.session, dispatch="ctx_next", terminal="term_next")
        self.store.replace_session(1, "coder", successor, previously=self.session)
        self.assertEqual(self.leases()[0].session, successor)

    def test_reviewer_can_start_without_a_prior_dispatch(self):
        self.store.open_lease(1, "reviewer", repository=REPO, session=self.session, stage="Reviewing", commit="a" * 40)
        self.assertEqual(self.leases()[0].role, "reviewer")

    def test_release_can_finish_without_a_dispatch(self):
        self.store.begin_release(1, "manual", "clear", [], None)
        self.store.finish_release("manual")
        self.assertTrue(self.store.release_receipt("manual")["finished"])

    def test_legacy_receipt_is_bound_to_the_released_review_session(self):
        from fleet.tracking.api import Project, Tracking
        from fleet.tracking.api.leases import APIError, write_lease

        tracking = Tracking({REPO: Project(self.project.database)}, None)
        self.store.open_lease(1, "reviewer", repository=REPO, session=self.session, stage="Reviewing", commit="a" * 40)
        receipt = {"action": "verdict_receipt", "role": "reviewer", **self.owner}
        delete = receipt | {"action": "delete", "commit": "a" * 40, "verdict_url": "https://github.test/1"}
        with self.assertRaises(APIError):
            write_lease(tracking, REPO, 1, delete | {"commit": "b" * 40})
        self.assertEqual(len(self.leases()), 1)
        write_lease(tracking, REPO, 1, delete)
        self.assertEqual(self.leases(), [])
        self.assertEqual(write_lease(tracking, REPO, 1, receipt), {"url": delete["verdict_url"]})
        for field in self.owner:
            with self.assertRaises(APIError):
                write_lease(tracking, REPO, 1, receipt | {field: "other"})
