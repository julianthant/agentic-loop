import json
import unittest

import tests.cli.test_controls as controls
from fleet.store import LeaseSession, open_project
from fleet.tracking.api import Project, Tracking

OTHER = "example-org/other-app"


class StartBalanceTest(unittest.TestCase):
    setUp = controls.ControlsTest.setUp
    read_usage = controls.ControlsTest.read_usage
    orca_at = controls.ControlsTest.orca_at
    fleet = controls.ControlsTest.fleet
    leases = controls.ControlsTest.leases

    def busy_codex_elsewhere(self):
        other = self.root.parent / "other.sqlite3"
        Tracking({controls.REPO: Project(self.database), OTHER: Project(other)}, None,
                 accounts_database=self.accounts.path).register_projects()
        with open_project(other) as store:
            store.open_lease(3, "coder", repository=OTHER, stage="Coding",
                             session=LeaseSession("ctx_other", "term_other", "mac", "acct-spare", controls.SOL, "normal"))

    def test_a_manual_start_counts_coders_in_every_registered_project(self):
        self.busy_codex_elsewhere()
        code, out, err = self.fleet("start", "7")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(json.loads(out)["route"], controls.OPUS)

    def test_a_manual_restart_counts_other_projects_but_not_its_outgoing_lease(self):
        self.assertEqual(self.fleet("start", "7")[0], 0)
        self.busy_codex_elsewhere()
        code, out, err = self.fleet("restart", "7")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(json.loads(out)["route"], controls.OPUS)
