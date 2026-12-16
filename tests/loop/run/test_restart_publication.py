from unittest.mock import DEFAULT, patch

from fleet.loop.decide import Action
from fleet.loop.run import actions
from fleet.loop.run.inputs import read_ticket
from fleet.loop.run.restart import restart
from fleet.orca import OrcaError
from fleet.store import coder_sessions, open_project
from fleet.store.accounts import AccountsStoreError

from .support import MACHINE, ROUTE, LoopCase, row


class RestartPublicationTest(LoopCase):
    hosts = ("mac", "pc")

    def setUp(self):
        super().setUp()
        self.tracking.rows = [row(status="In Progress")]
        self.open_lease(age=16 * 60)

    def test_local_environment_write_retries_without_restarting_or_prompting(self):
        orca = self.orcas["mac"]
        record = self.accounts.record_check
        writes = []

        def fail_once(kind, result):
            if kind.startswith("worker_environment:"):
                writes.append(result["values"])
                if len(writes) == 1:
                    raise AccountsStoreError("write interrupted")
            return record(kind, result)

        with (patch.object(self.accounts, "record_check", fail_once),
              patch.object(actions, "worktree_head", return_value="1" * 40)):
            self.check()
            [lease] = self.leases()
            session = lease.session
            self.assertEqual(lease.restarts, 1)
            self.assertIsNone(self.accounts.read_worker_environment(session.terminal))
            self.assertIsNone(self.accounts.check_state(f"worker_brief:{session.terminal}")["result"])
            with open_project(self.project.database) as store:
                bases = {item["dispatch"]: item["base"] for item in coder_sessions(store, 1)}
            self.assertEqual(bases[session.dispatch], "1" * 40)
            self.check()
            self.assertEqual(self.accounts.read_worker_environment(session.terminal)["values"]["FLEET_DISPATCH_ID"],
                             session.dispatch)
            self.check()
        self.assertEqual(writes, [writes[0], writes[0]])
        self.assert_published_once(orca, session)

    def test_remote_bind_retries_on_the_successor_host_after_predecessor_cleanup(self):
        old, remote = self.orcas["mac"], self.orcas["pc"]
        [lease] = self.leases()
        _, info = read_ticket(self.tracking.rows[0], MACHINE["tiers"])
        with patch.object(remote, "bind_worker_environment", wraps=remote.bind_worker_environment,
                          side_effect=[OrcaError("bind interrupted"), DEFAULT]) as bind:
            with self.assertRaisesRegex(OrcaError, "bind interrupted"):
                restart(remote, old, self.accounts, self.project, info, actions.Seat("pc", "acct-pc", ROUTE, "normal"),
                        Action("restart", 1, "coder", 1, "normal"), lease, tracking=self.tracking,
                        run="run_fleet", machine=MACHINE, tracking_url=self.tracking.url)
            self.assertIn(("stop_worker", {"dispatch": "ctx_old_1", "terminal": "term_old_1"}), old.calls)
            [successor] = self.leases()
            session = successor.session
            self.assertEqual(session.host, "pc")
            self.assertIsNone(self.accounts.check_state(f"worker_brief:{session.terminal}")["result"])
            self.check()
            self.assertEqual(bind.call_count, 2)
            self.assertEqual(*bind.call_args_list)
            terminal, values = bind.call_args.args
            self.assertEqual((terminal, values["FLEET_DISPATCH_ID"]), (session.terminal, session.dispatch))
            self.assertEqual(values["FLEET_API_URL"], self.tracking.url)
            self.check()
            self.assertEqual(bind.call_count, 2)
        self.assert_published_once(remote, session)

    def assert_published_once(self, orca, session):
        self.assertEqual(self.leases()[0].session, session)
        sent = self.accounts.check_state(f"worker_brief:{session.terminal}")["result"]
        self.assertEqual((sent["dispatch"], sent["sent"]), (session.dispatch, True))
        self.assertEqual([name for name, _ in orca.calls if name in ("start_worker", "send_text")], ["start_worker"])
