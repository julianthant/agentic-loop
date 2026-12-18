from unittest.mock import patch

from fleet.loop.run import rounds
from fleet.loop.run.custody import conflict_launch
from fleet.orca.adapter import retry_id

from . import test_launch_custody
from .test_landing import LandingCase


class RecoveryErrorTest(LandingCase):
    queue_conflict = test_launch_custody.RecoveredLaunchTest.queue_conflict
    lose = test_launch_custody.RecoveredLaunchTest.lose
    store_worker_receipt = test_launch_custody.RecoveredLaunchTest.store_worker_receipt

    def assert_surfaces(self, broken):
        self.queue_conflict()
        self.lose(lambda request, _operation: self.store_worker_receipt(retry_id(request), "ctx_bug", "term_bug"))
        with patch(f"fleet.loop.run.custody.{broken}", side_effect=KeyError(broken)), self.assertRaises(KeyError):
            conflict_launch(self.loop, self.project, self.ticket(), rounds.request_key(self.ticket()))
        self.assertEqual(self.leases(), [])

    def test_a_programming_error_while_reading_the_binding_is_not_swallowed(self):
        self.assert_surfaces("read_published")

    def test_a_programming_error_while_publishing_the_binding_is_not_swallowed(self):
        self.assert_surfaces("publish_environment")

    def test_paired_recovery_checks_the_published_binding_before_the_lease_exists(self):
        import io
        import json
        import os
        from contextlib import redirect_stdout

        from fleet.cli import main
        from fleet.orca.worker_environment import lease_environment, write_environment
        from fleet.store.accounts import AccountsStore
        from fleet.tracking.api import Tracking
        from fleet.tracking.api.leases import write_lease

        self.queue_conflict()
        orca = self.orcas["mac"]
        self.loop.local_host = "other"
        self.loop.machine = {**self.loop.machine, "accounts": {**self.loop.machine["accounts"], "local_host": "other"}}
        orca.terminal_replies.append((0, '{"progress": "progress", "log": [0, ""], "status": [0, ""]}'))

        def plant(request, operation):
            orca.environment = "paired"
            self.store_worker_receipt(retry_id(request), "ctx_paired", "term_paired", host="paired")

        self.lose(plant)
        repo = self.project.repository
        api = Tracking({repo: self.project}, None, accounts_database=self.accounts.path)
        paired = AccountsStore(self.dir / "paired.sqlite3")
        values = lease_environment(repo, 1, "coder", self.project.database, remote_worktree=str(self.worktree),
                                   tracking_url=self.tracking.url)
        write_environment(paired, "term_paired", values | {"FLEET_DISPATCH_ID": "ctx_paired"})

        def request(req, timeout):
            self.assertTrue(req.full_url.startswith(self.tracking.url + "/api/leases?"))
            self.assertEqual(req.get_header("Authorization"), "Bearer test-token")
            self.assertEqual(self.leases(), [])
            return io.BytesIO(json.dumps(write_lease(api, repo, 1, json.loads(req.data))).encode())

        def show(argv, timeout):
            output = io.StringIO()
            with (patch.dict(os.environ, {"FLEET_API_TOKEN": "test-token"}, clear=True),
                  patch("fleet.cli.lease.local_store", return_value=paired),
                  patch("fleet.cli.track.urlopen", request), redirect_stdout(output)):
                with patch.dict(os.environ, {"FLEET_API_TOKEN": ""}):
                    self.assertEqual(main(argv[1:]), 1)
                self.assertEqual(main([*argv[1:-1], "wrong-dispatch"]), 1)
                self.assertEqual(output.getvalue(), "")
                code = main(argv[1:])
            self.assertNotIn("FLEET_PROJECT", output.getvalue())
            return code, output.getvalue()

        with patch.object(orca, "terminal_output", show):
            status, session = conflict_launch(self.loop, self.project, self.ticket(), rounds.request_key(self.ticket()))
        self.assertEqual((status, session.dispatch), ("accepted", "ctx_paired"))
        self.assertEqual(self.leases()[0].session, session)
        self.assertFalse(any(name == "bind_worker_environment" for name, _ in orca.calls))
