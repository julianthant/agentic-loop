import json
import unittest

import tests.cli.test_controls as controls
from fleet.store import LeaseSession, open_project
from fleet.tracking.api import Project, Tracking

OTHER = "example-org/other-app"


class StartBalanceTest(unittest.TestCase):
    def setUp(self):
        controls.ControlsTest.setUp(self)
        with (self.config / "config.toml").open("a", encoding="utf-8") as config:
            config.write("[split]\nunleased = []\n")

    read_usage = controls.ControlsTest.read_usage
    orca_at = controls.ControlsTest.orca_at
    fleet = controls.ControlsTest.fleet
    leases = controls.ControlsTest.leases

    def busy_elsewhere(self, issue=3, account="acct-spare", route=controls.SOL):
        other = self.root.parent / "other.sqlite3"
        Tracking({controls.REPO: Project(self.database), OTHER: Project(other)}, None,
                 accounts_database=self.accounts.path).register_projects()
        with open_project(other) as store:
            store.open_lease(issue, "coder", repository=OTHER, stage="Coding",
                             session=LeaseSession("ctx_other", "term_other", "mac", account, route, "normal"))

    def test_a_manual_start_counts_coders_in_every_registered_project(self):
        self.busy_elsewhere()
        code, out, err = self.fleet("start", "7")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(json.loads(out)["route"], controls.OPUS)

    def test_a_manual_restart_keeps_a_same_numbered_coder_from_another_project(self):
        self.assertEqual(self.fleet("start", "7")[0], 0)
        self.busy_elsewhere(issue=7)
        code, out, err = self.fleet("restart", "7")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(json.loads(out)["route"], controls.OPUS)

    def test_a_manual_restart_waits_until_the_only_seat_is_free(self):
        self.assertEqual(self.fleet("start", "7")[0], 0)
        self.busy_elsewhere(issue=7, account="acct-claude", route=controls.OPUS)
        [old] = self.leases()
        self.assertEqual(self.fleet("restart", "7")[0], 75)
        self.assertEqual(self.leases()[0].session, old.session)
        controls.ControlsTest.allow_successor(self)
        code, out, err = self.fleet("restart", "7")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(json.loads(out)["route"], controls.SOL)
