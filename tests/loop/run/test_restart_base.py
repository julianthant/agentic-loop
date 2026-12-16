from unittest.mock import patch

from fleet.loop.decide import Action
from fleet.loop.run import actions
from fleet.loop.run.inputs import read_ticket
from fleet.loop.run.restart import restart, retry_publication
from fleet.orca import OrcaError
from fleet.store import ProjectStore, coder_sessions, open_project, record_session_base
from tests.cli.test_review import CODER, SHA, CommandCase

from .support import MACHINE, LoopCase, row


class RestartBaseTest(LoopCase):
    hosts = ("mac", "pc")

    def setUp(self):
        super().setUp()
        self.tracking.rows = [row(status="In Progress")]
        self.open_lease(age=960)
        [self.old] = self.leases()
        with open_project(self.project.database) as store:
            self.assertTrue(record_session_base(store, 1, self.old.session.dispatch, "1" * 40))

    def replace_coder(self, host, **options):
        _, info = read_ticket(self.tracking.rows[0], MACHINE["tiers"])
        return restart(self.orcas[host], self.orcas["mac"], self.accounts, self.project, info,
                       actions.Seat(host, f"acct-{host}", CODER["route"], "normal"),
                       Action("restart", 1, "coder", 1, "normal"), self.old, tracking=self.tracking,
                       run="run_fleet", machine=MACHINE, tracking_url=self.tracking.url, orcas=self.orcas, **options)

    def sessions(self):
        with open_project(self.project.database) as store:
            return coder_sessions(store, 1)

    def assert_review(self, session):
        history = self.sessions()
        self.assertEqual([item["base"] for item in history], ["1" * 40, "2" * 40])
        self.assertEqual(history[-1]["dispatch"], session.dispatch)
        review = CommandCase()
        self.addCleanup(review.doCleanups)
        review.setUp()
        review.tracking.coder_sessions = history
        code, output = review.invoke("review", SHA)
        self.assertEqual(code, 0, output)
        self.assertEqual(review.tracking.authors["reviewer"], session.route)
        self.assertNotEqual(review.orca.starts[0]["model"], session.route.split("/")[1])

    def test_cross_host_transfer_interruption_replays_the_reserved_destination_commit(self):
        remote = self.orcas["pc"]

        def destination(orca, path):
            self.assertIs(orca, remote)
            self.assertEqual(path, remote.worktrees["task/a"])
            self.assertIn("stop_worker", [name for name, _ in self.orcas["mac"].calls])
            self.assertEqual(remote.workers, [])
            return "2" * 40

        with patch.object(actions, "worktree_head", side_effect=destination) as read:
            with patch.object(ProjectStore, "restart_session", side_effect=OSError("interrupted")):
                with self.assertRaisesRegex(OSError, "interrupted"):
                    self.replace_coder("pc")
            self.assertEqual(len(self.sessions()), 1)
            session = self.replace_coder("pc")
        read.assert_called_once()
        self.assertEqual(len(remote.workers), 1)
        self.assert_review(session)

    def test_base_is_visible_at_transfer_even_if_publication_never_begins(self):
        def interrupt(session):
            self.assertEqual(self.sessions()[-1]["base"], "2" * 40)
            raise OSError("interrupted")

        with patch.object(actions, "worktree_head", return_value="2" * 40):
            with self.assertRaisesRegex(OSError, "interrupted"):
                self.replace_coder("mac", committed=interrupt)
        [lease] = self.leases()
        with patch.object(actions, "worktree_head", return_value="3" * 40) as read:
            for _ in range(2):
                retry_publication(self.orcas["mac"], self.accounts, self.project.database, lease)
        read.assert_not_called()
        self.assertEqual(len(self.orcas["mac"].workers), 1)
        self.assert_review(lease.session)

    def test_missing_head_refuses_before_launch_and_allows_retry(self):
        with patch.object(actions, "git", return_value=(1, "missing")):
            with self.assertRaisesRegex(OrcaError, "destination HEAD"):
                self.replace_coder("mac")
        self.assertEqual(self.orcas["mac"].workers, [])
        self.assertEqual(self.leases()[0].session, self.old.session)
        with patch.object(actions, "git", return_value=(0, "2" * 40)):
            session = self.replace_coder("mac")
        self.assertEqual(len(self.orcas["mac"].workers), 1)
        self.assert_review(session)
