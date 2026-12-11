import json
from time import time

from fleet.store import open_project
from tests.cli.controls_support import REPO, ControlsCase

DAY = 24 * 60 * 60
FIX = "1. The retry is unbounded. Checkable: yes (test)\n2. The doc is stale. Checkable: no\n"


class FindingsTest(ControlsCase):
    def record(self, issue, verdict, findings, at):
        with open_project(self.database) as store, store._connection as connection:
            connection.execute(
                "INSERT INTO verdicts (repository, issue, sha, verdict, findings, recorded_at, tier, source) "
                "VALUES (?, ?, ?, ?, ?, ?, 'normal', 'review')", (REPO, issue, f"{issue:040x}", verdict, findings, at))

    def test_list_prints_each_blocker_in_the_window_and_the_count_per_check(self):
        self.record(7, "FIX", FIX, time())
        self.record(8, "PUSH", "1. Nothing blocks. Checkable: yes (lint)", time())
        self.record(9, "FIX", "1. Too old. Checkable: yes (lint)", time() - 30 * DAY)

        code, out, err = self.fleet("findings", "list", "--since", "7")

        self.assertEqual((code, err), (0, ""))
        listed = json.loads(out)
        self.assertEqual((listed["days"], listed["verdicts"], listed["counts"]), (7, 1, {"test": 1, "no": 1}))
        self.assertEqual([(blocker["issue"], blocker["sha"], blocker["checkable"], blocker["check"], blocker["text"])
                          for blocker in listed["blockers"]],
                         [(7, "0000000", "yes", "test", "The retry is unbounded."), (7, "0000000", "no", "", "The doc is stale.")])

    def test_list_cuts_long_blockers_unless_asked_for_them_whole(self):
        self.record(7, "FIX", "1. " + "x" * 500 + " Checkable: no", time())

        [cut] = json.loads(self.fleet("findings", "list")[1])["blockers"]
        [whole] = json.loads(self.fleet("findings", "list", "--full")[1])["blockers"]

        self.assertEqual((len(cut["text"]), len(whole["text"])), (240, 500))

    def test_list_refuses_a_window_shorter_than_a_day(self):
        with self.assertRaises(SystemExit):
            self.fleet("findings", "list", "--since", "0")

    def test_start_runs_one_read_only_session_a_day_on_the_orchestrator_model(self):
        code, _, err = self.fleet("findings", "start")

        self.assertEqual((code, err), (0, ""))
        [start] = self.starts()
        self.assertEqual((start["model"], start["title"]), ("opus", "findings · opus"))
        for expected in ("Read-only", "publish no ticket", "correct skill", "fleet findings list --since 7 --full", REPO):
            self.assertIn(expected, start["brief"])
        self.assertEqual(self.leases(), [])
        self.fleet("findings", "start")
        self.assertEqual(len(self.orca.workers), 1)
