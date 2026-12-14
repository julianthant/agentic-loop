from unittest.mock import patch

from tests.cli.controls_support import ControlsCase


class RerouteStopTest(ControlsCase):
    def start_old(self):
        self.assertEqual(self.fleet("start", "7")[0], 0)
        [lease] = self.leases()
        return lease.session

    def reroute(self, old):
        start = self.orca.start_worker
        seen = []

        def start_after_stop(**fields):
            prepare = fields["before_start"]

            def observed():
                prepared = prepare()
                seen.append(next(worker["state"] for worker in self.orca.workers if worker["dispatchId"] == old.dispatch))
                return prepared

            return start(**fields | {"before_start": observed})

        with patch.object(self.orca, "start_worker", start_after_stop):
            code, _, err = self.fleet("reroute", "7", "--tier", "hard")
        return code, err, seen

    def test_reroute_starts_the_new_coder_only_after_the_old_one_stopped(self):
        old = self.start_old()
        code, err, seen = self.reroute(old)
        self.assertEqual((code, err, seen), (0, "", ["stopped"]))
        [lease] = self.leases()
        self.assertNotEqual(lease.session.dispatch, old.dispatch)
        self.assertEqual(len(self.live_workers()), 1)

    def test_reroute_with_an_unconfirmed_stop_starts_nothing_and_holds_the_ticket(self):
        old = self.start_old()
        self.orca.harness[old.dispatch] = {"worker": {"agentTerminalHandle": old.terminal, "state": "ready"}}
        code, err, seen = self.reroute(old)
        self.assertEqual((code, seen), (1, []))
        self.assertIn("not confirmed stopped", err)
        self.assertEqual(len(self.starts()), 2)
        self.assertEqual(len(self.orca.workers), 1)
        self.assertEqual(self.leases()[0].session.dispatch, old.dispatch)
        holds = self.accounts.uncertain_launches(self.database)
        self.assertIn((7, "predecessor close unconfirmed"), [(hold["issue"], hold["reason"]) for hold in holds])
