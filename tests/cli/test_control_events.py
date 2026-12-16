import unittest
from collections import Counter
from unittest.mock import patch

from fleet.loop.run.custody import reconcile
from fleet.orca import OrcaError
from fleet.store import LeaseSession, open_project
from tests.cli import test_controls as controls
from tests.store.test_events import logged


class ControlEventTest(unittest.TestCase):
    setUp = controls.ControlsTest.setUp
    allow_successor = controls.ControlsTest.allow_successor
    orca_at = controls.ControlsTest.orca_at
    read_usage = controls.ControlsTest.read_usage
    fleet = controls.ControlsTest.fleet
    leases = controls.ControlsTest.leases

    def kinds(self):
        return Counter((issue, role, kind) for issue, role, kind, *_ in logged(self.database))

    def start(self):
        self.assertEqual(self.fleet("start", "7")[0], 0)
        [lease] = self.leases()
        return lease

    def test_a_start_logs_started_once_with_its_route_and_account(self):
        lease = self.start()
        self.assertEqual(logged(self.database), [(7, "coder", "started", controls.SOL, "acct-codex",
                                                  lease.session.dispatch, "by hand")])

    def test_a_failed_start_logs_no_started_event(self):
        with patch.object(self.orca, "start_worker", side_effect=OrcaError("launch failed")):
            self.assertNotEqual(self.fleet("start", "7")[0], 0)
        self.assertEqual(self.leases(), [])
        self.assertEqual(logged(self.database), [])

    def test_a_restart_logs_restarted_once_and_the_stopped_worker_exit_once(self):
        self.allow_successor()
        old = self.start()
        self.assertEqual(self.fleet("restart", "7")[0], 0)
        [new] = self.leases()
        self.orca.harness[new.session.dispatch] = {"projection": {"liveness": {"verdict": "live"}}}
        reconcile({"mac": self.orca}, self.accounts, {})
        self.assertEqual(self.kinds(), Counter({(7, "coder", "started"): 1, (7, "coder", "restarted"): 1,
                                                (7, "coder", "worker_exited"): 1}))
        [restarted] = [row for row in logged(self.database) if row[2] == "restarted"]
        self.assertEqual(restarted[6], "by hand")
        self.assertIn(old.session.dispatch, [row[5] for row in logged(self.database) if row[2] == "worker_exited"])

    def test_a_reroute_logs_rerouted_once_and_no_restart(self):
        self.start()
        self.assertEqual(self.fleet("reroute", "7", "--tier", "hard")[0], 0)
        kinds = self.kinds()
        self.assertEqual((kinds[(7, "coder", "rerouted")], kinds[(7, "coder", "restarted")]), (1, 0))
        [rerouted] = [row for row in logged(self.database) if row[2] == "rerouted"]
        self.assertEqual((rerouted[3], rerouted[6]), (controls.OPUS, "by hand: to hard"))

    def test_the_same_route_still_logs_restarted_for_a_new_worker(self):
        self.allow_successor()
        old = self.start()
        self.assertEqual(self.fleet("reroute", "7", "--route", controls.SOL)[0], 0)
        [new] = self.leases()
        self.assertNotEqual(new.session.dispatch, old.session.dispatch)
        records = [row for row in logged(self.database) if row[2] in ("rerouted", "restarted")]
        self.assertEqual([(row[2], row[5], row[6]) for row in records], [("restarted", new.session.dispatch, "by hand")])

    def test_a_cross_provider_reroute_is_attributed_to_the_successor(self):
        self.start()
        self.assertEqual(self.fleet("reroute", "7", "--route", controls.OPUS)[0], 0)
        [new] = self.leases()
        [event] = [row for row in logged(self.database) if row[2] == "rerouted"]
        self.assertEqual(event[3:6], (controls.OPUS, "acct-claude", new.session.dispatch))

    def test_a_refused_reroute_logs_only_when_a_later_restart_accepts_a_successor(self):
        for target in (("--tier", "hard"), ("--route", controls.OPUS)):
            with self.subTest(target=target):
                self.setUp()
                self.start()
                with patch.object(self.orca, "start_worker", side_effect=OrcaError("launch failed")):
                    for _ in range(2):
                        self.assertNotEqual(self.fleet("reroute", "7", *target)[0], 0)
                [lease] = self.leases()
                self.assertEqual((lease.session.tier, lease.session.route)[target[0] == "--route"], target[1])
                self.assertEqual(self.kinds()[(7, "coder", "rerouted")], 0)
                self.assertEqual(self.fleet("restart", "7")[0], 0)
                [new] = self.leases()
                self.assertEqual(new.session.route, controls.OPUS)
                records = [row for row in logged(self.database) if row[2] in ("rerouted", "restarted")]
                self.assertEqual([(row[2], row[5], row[6]) for row in records],
                                 [("rerouted", new.session.dispatch, f"by hand: to {target[1]}")])

    def test_a_handoff_logs_handed_off_once(self):
        self.allow_successor()
        old = self.start()
        path = self.root.parent / "handoff.md"
        path.write_text("next: push the fix\n", encoding="utf-8")
        code, _, err = self.fleet("handoff", "--file", str(path), "--issue", "7", "--role", "coder",
                                  "--dispatch", old.session.dispatch)
        self.assertEqual((code, err), (0, ""))
        [handed] = [row for row in logged(self.database) if row[2] == "handed_off"]
        [lease] = self.leases()
        self.assertEqual((handed[5], handed[6]), (lease.session.dispatch, f"by hand: from {controls.SOL} on acct-codex"))
        self.assertEqual(self.kinds()[(7, "coder", "restarted")], 0)

    def test_a_release_logs_released_once_per_lease(self):
        self.start()
        with open_project(self.database) as store:
            store.open_lease(7, "reviewer", repository=controls.REPO, stage="Reviewing",
                             session=LeaseSession("review-dispatch", "review-pane", "mac", "acct-claude",
                                                  controls.OPUS, "normal"))
        with patch("fleet.cli.release.GitHub", autospec=True):
            for _ in range(2):
                self.assertEqual(self.fleet("release", "7", "--reason", "Operator away", "--request", "orchestrator-7")[0], 0)
        kinds = self.kinds()
        self.assertEqual((kinds[(7, "coder", "released")], kinds[(7, "reviewer", "released")]), (1, 1))
        self.assertEqual([row[6] for row in logged(self.database) if row[2] == "released"], ["by hand", "by hand"])
