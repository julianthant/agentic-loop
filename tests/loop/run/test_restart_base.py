from dataclasses import asdict
from unittest.mock import patch

from fleet.loop.decide import Action
from fleet.loop.run import actions
from fleet.loop.run.inputs import read_ticket
from fleet.loop.run.restart import restart, retry_publication
from fleet.orca import OrcaError
from fleet.store import SessionMismatch, coder_sessions, open_project, record_session_base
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
        review.tracking.lease("coder")["session"] = asdict(session)
        for account in review.tracking.accounts:
            account["key"]["host"] = session.host
        code, output = review.invoke("review", SHA, dispatch=session.dispatch, terminal=session.terminal)
        self.assertEqual(code, 0, output)
        self.assertEqual(review.tracking.authors["reviewer"], session.route)
        self.assertNotEqual(review.orca.starts[0]["model"], session.route.split("/")[1])

    def test_cross_host_transfer_interruption_replays_the_reserved_destination_commit(self):
        remote = self.orcas["pc"]

        remote.environment, remote.timeout = "paired", 30

        def destination(argv, timeout):
            if argv[0] == "python3":
                self.assertIn(remote.worktrees["task/a"], argv)
                return 0, '{"progress": "", "log": [0, ""], "status": [0, ""]}'
            self.assertIn("stop_worker", [name for name, _ in self.orcas["mac"].calls])
            self.assertEqual(remote.workers, [])
            self.assertEqual(argv, ["git", "-C", remote.worktrees["task/a"], "rev-parse", "--verify", "HEAD^{commit}"])
            return 0, "2" * 40

        with patch.object(remote, "terminal_output", side_effect=destination) as read:
            with patch("fleet.store.submissions.record_session_base", return_value=False):
                with self.assertRaisesRegex(SessionMismatch, "starting commit"):
                    self.replace_coder("pc")
            self.assertEqual(len(self.sessions()), 1)
            session = self.replace_coder("pc")
        self.assertEqual([call.args[0][0] for call in read.call_args_list].count("git"), 1)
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
        with open_project(self.project.database) as store:
            self.assertTrue(store.hold_answer("msg_q", self.old.session.dispatch, "Keep the edits."))
        with patch.object(actions, "git", return_value=(1, "missing")):
            with self.assertRaisesRegex(OrcaError, "destination HEAD"):
                self.replace_coder("mac")
        self.assertEqual(self.orcas["mac"].workers, [])
        self.assertEqual(self.leases()[0].session, self.old.session)
        with patch.object(actions, "git", return_value=(0, "2" * 40)):
            session = self.replace_coder("mac")
        self.assertEqual(len(self.orcas["mac"].workers), 1)
        self.assert_review(session)
        starts = [fields for name, fields in self.orcas["mac"].calls if name == "start_worker"]
        self.assertIn("Keep the edits.", starts[-1]["brief"])

    def test_drift_after_the_initial_worktree_check_refuses_the_replacement(self):
        orca = self.orcas["mac"]
        with patch.object(orca, "worktree_branch", return_value="task/other"):
            with self.assertRaisesRegex(OrcaError, "destination HEAD"):
                self.replace_coder("mac")
        self.assertEqual(orca.workers, [])
        self.assertEqual(len(self.sessions()), 1)

    def test_paired_brief_failure_leaves_the_incumbent_running_and_allows_retry(self):
        remote = self.orcas["pc"]
        remote.environment, remote.timeout = "paired", 30
        with patch.object(actions, "worker_brief", side_effect=OrcaError("paired brief unavailable")):
            with self.assertRaisesRegex(OrcaError, "paired brief unavailable"):
                self.replace_coder("pc")
        self.assertFalse(any(name in ("stop_worker", "close_terminal") for name, _ in self.orcas["mac"].calls))
        self.assertEqual(remote.workers, [])
        self.assertEqual(self.leases()[0].session, self.old.session)
        with patch.object(remote, "terminal_output", side_effect=[
            (0, '{"progress": "", "log": [0, ""], "status": [0, ""]}'),
            (0, "2" * 40),
        ]):
            session = self.replace_coder("pc")
        self.assertEqual(len(remote.workers), 1)
        self.assert_review(session)
