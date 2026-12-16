from dataclasses import replace
from threading import Event, local
from unittest.mock import DEFAULT, patch

from fleet.loop.decide import Action
from fleet.loop.run import actions
from fleet.loop.run.custody import restart_request_key, saved_intent
from fleet.orca import OrcaError
from fleet.store import ProjectStore, StoreError, open_project
from fleet.store.accounts import AccountsStoreError

from .support import REPO, LoopCase, row


class ReplacementAdmissionTest(LoopCase):
    def setUp(self):
        super().setUp()
        self.tracking.rows = [row(status="In Progress")]
        self.open_lease(age=16 * 60)
        self.orca = self.orcas["mac"]

    def test_next_check_recovers_every_interruption_before_admission(self):
        for error in (OrcaError, OSError, StoreError, AccountsStoreError):
            for step in ("freeze_brief", "ticket_round", "ensure_worktree", "worker_brief", "reserve_replacement",
                         "worker_request", "check_state", "account_route", "orca_account", "start_worker", "admit"):
                with self.subTest(error=error, step=step):
                    self.setUp()
                    self.interrupt(step, error)

    def interrupt(self, step, error):
        owner = {"ticket_round": ProjectStore, "reserve_replacement": ProjectStore,
                 "ensure_worktree": self.orca, "start_worker": self.orca,
                 "check_state": self.accounts, "admit": self.accounts}.get(step, actions)
        freeze = ProjectStore.freeze_brief
        active = local()
        failed = []

        def fail():
            failed.append(step)
            raise error("interrupted before admission")

        def frozen(*args, **kwargs):
            result = freeze(*args, **kwargs)
            active.frozen = True
            if step == "freeze_brief":
                fail()
            return result

        def once(*args, **kwargs):
            if (getattr(active, "frozen", False) and not failed
                    and (step != "check_state" or args[0].startswith("worker_start:"))):
                fail()
            return original(*args, **kwargs)

        with patch.object(ProjectStore, "freeze_brief", frozen):
            if step == "freeze_brief":
                self.check()
            else:
                original = getattr(owner, step)
                with patch.object(owner, step, once):
                    self.check()
        self.assertEqual(failed, [step])
        self.assertEqual(self.orca.workers, [])
        self.assertFalse(any(name in ("stop_worker", "close_terminal") for name, _ in self.orca.calls))
        self.assertEqual(self.leases()[0].session.dispatch, "ctx_old_1")
        self.check()
        [worker] = self.orca.workers
        self.assertEqual(self.leases()[0].session.dispatch, worker["dispatchId"])

    def test_admission_losing_custody_retires_the_intent_before_fencing_or_launching(self):
        admit = self.accounts.admit
        requests = []

        def race(*args, **kwargs):
            result = admit(*args, **kwargs)
            request = kwargs["base"]
            requests.append(request)
            with open_project(self.project.database) as store:
                store.cancel_replacement(request)
                store.reserve_replacement(1, "coder", "another-request")
            return result

        with patch.object(self.accounts, "admit", race):
            self.check()
        [request] = requests
        self.assertIsNone(saved_intent(self.accounts, request))
        self.assertEqual(self.orca.workers, [])
        self.assertFalse(any(name in ("stop_worker", "close_terminal") for name, _ in self.orca.calls))
        self.assertEqual(self.leases()[0].session.dispatch, "ctx_old_1")

    def test_frozen_brief_cannot_follow_a_deleted_lease_into_an_empty_or_reclaimed_slot(self):
        for retry in (False, True):
            for reclaim in (False, True):
                with self.subTest(retry=retry, reclaim=reclaim):
                    self.setUp()
                    self.delete_before_reservation(retry, reclaim)

    def delete_before_reservation(self, retry, reclaim):
        [lease] = self.leases()
        successor = replace(lease.session, dispatch="ctx_new", terminal="term_new")
        requests = []

        def setup(**kwargs):
            if retry and not admit.called:
                return "/worktree"
            with open_project(self.project.database) as store:
                requests.append(store.replacement_request(lease.session.dispatch))
                store.delete_lease(1, "coder", session=lease.session)
                if reclaim:
                    store.open_lease(1, "coder", repository=REPO, stage="Coding", session=successor)
            return "/worktree"

        with (patch.object(self.accounts, "admit", wraps=self.accounts.admit,
                           side_effect=[(None, "no free sessions"), DEFAULT] if retry else None) as admit,
              patch.object(self.orca, "ensure_worktree", setup),
              patch.object(actions, "publish_environment") as publish):
            self.check()
        [request] = requests
        self.assertTrue(request)
        self.assertEqual(admit.call_count, int(retry))
        self.assertEqual(self.orca.workers, [])
        publish.assert_not_called()
        self.assertEqual([row.session for row in self.leases()], [successor] if reclaim else [])
        with open_project(self.project.database) as store:
            self.assertIsNone(store.replacement_request(successor.dispatch))

    def test_custody_lost_during_preparation_stops_launch_and_publication(self):
        requests = []

        def prepare(orca, path):
            with open_project(self.project.database) as store:
                request = store.replacement_request("ctx_old_1")
                requests.append(request)
                store.cancel_replacement(request)
                store.reserve_replacement(1, "coder", "other-request")

        with (patch.object(actions, "worktree_head", prepare),
              patch.object(actions, "publish_environment") as publish):
            self.check()
        [request] = requests
        self.assertTrue(request)
        self.assertIsNone(saved_intent(self.accounts, request))
        self.assertEqual(self.orca.workers, [])
        publish.assert_not_called()
        with open_project(self.project.database) as store:
            self.assertEqual(store.replacement_request("ctx_old_1"), "other-request")

    def test_discovery_retry_requires_positive_custody_before_sending_the_brief_again(self):
        requests, retried = [], []

        def discovery_timeout(**launch):
            launch["before_start"]()
            with open_project(self.project.database) as store:
                requests.append(store.replacement_request("ctx_old_1"))
            with patch.object(ProjectStore, "replacement_request", return_value=None):
                launch["before_retry"]("retry")
            retried.append(launch["brief"])

        with patch.object(self.orca, "start_worker", discovery_timeout):
            self.check()
        [request] = requests
        self.assertTrue(request)
        self.assertIsNone(saved_intent(self.accounts, request))
        self.assertEqual(retried, [])

    def test_submission_excludes_revocation_through_start_and_discovery_retry(self):
        for reclaim in (False, True):
            with self.subTest(reclaim=reclaim):
                self.setUp()
                self.race_submission(reclaim)

    def race_submission(self, reclaim):
        [lease] = self.leases()
        start = self.orca.start_worker
        blocked, published = [], []

        def revoke(stage):
            try:
                with open_project(self.project.database) as store:
                    store.delete_lease(1, "coder", session=lease.session)
                    if reclaim:
                        successor = replace(lease.session, dispatch="ctx_new", terminal="term_new")
                        store.open_lease(1, "coder", repository=REPO, stage="Coding", session=successor)
            except StoreError as error:
                blocked.append((stage, str(error)))

        def submit(**launch):
            launch.pop("before_start")()
            revoke("start")
            with open_project(self.project.database) as store:
                store.open_lease(2, "coder", repository=REPO, stage="Coding",
                                 session=replace(lease.session, dispatch="ctx_other", terminal="term_other"))
                store.delete_lease(2, "coder")
            launch["before_retry"]("retry")
            revoke("retry")
            result = start(**launch)
            revoke("receipt")
            return result

        def publish(orca, accounts, session, values, **kwargs):
            published.append((session, self.leases()[0].session))

        with patch.object(self.orca, "start_worker", submit), patch.object(actions, "publish_environment", publish):
            self.check()
        self.assertEqual([stage for stage, error in blocked if "submission" in error], ["start", "retry", "receipt"])
        [worker] = self.orca.workers
        [current] = self.leases()
        self.assertEqual(current.session.dispatch, worker["dispatchId"])
        self.assertEqual(published, [(current.session, current.session)])

    def test_receipt_cannot_publish_after_deletion_reclaim_or_custody_change(self):
        for change in ("delete", "reclaim", "cancel"):
            with self.subTest(change=change):
                self.setUp()
                self.revoke_before_transfer(change)

    def revoke_before_transfer(self, change):
        [lease] = self.leases()
        successor = replace(lease.session, dispatch="ctx_new", terminal="term_new")
        transfer = ProjectStore.restart_session
        changed = []

        def revoke(store, *args, **kwargs):
            with open_project(self.project.database) as other:
                if change == "cancel":
                    other.cancel_replacement(other.replacement_request(lease.session.dispatch))
                else:
                    other.delete_lease(1, "coder", session=lease.session)
                    if change == "reclaim":
                        other.open_lease(1, "coder", repository=REPO, stage="Coding", session=successor)
                changed.append(change)
            return transfer(store, *args, **kwargs)

        with (patch.object(ProjectStore, "restart_session", revoke),
              patch.object(actions, "publish_environment") as publish):
            self.check()
        self.assertEqual(changed, [change])
        publish.assert_not_called()
        [worker] = self.orca.workers
        self.assertEqual(worker["state"], "stopped")
        expected = {"delete": [], "reclaim": [successor], "cancel": [lease.session]}
        self.assertEqual([row.session for row in self.leases()], expected[change])

    def test_publication_failure_leaves_the_committed_successor_as_owner(self):
        with patch.object(actions, "publish_environment", side_effect=OrcaError("publication interrupted")) as publish:
            self.check()
        publish.assert_called_once()
        [worker] = self.orca.workers
        self.assertEqual(self.leases()[0].session.dispatch, worker["dispatchId"])
        self.assertEqual(worker["state"], "ready")

    def test_observation_leaves_an_in_progress_restart_alone(self):
        [lease] = self.leases()
        request = restart_request_key(self.accounts, self.project, Action("restart", 1, "coder", 1, "normal"), lease)
        with open_project(self.project.database) as store:
            store.freeze_brief(lease, request)
        release = Event()
        key = (REPO, "restart", 1, "coder", 1)
        self.assertTrue(self.jobs.submit(key, lambda: release.wait(10)))
        try:
            self.loop.check()
            self.jobs.join(("harness", REPO, 1, "coder", "ctx_old_1"), 5)
            with open_project(self.project.database) as store:
                self.assertEqual(store.replacement_request("ctx_old_1"), request)
        finally:
            release.set()
            self.jobs.wait(5)
