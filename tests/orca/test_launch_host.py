import unittest

from fleet.orca import Orca
from tests.orca.support import Runner, ok, served_project
from tests.orca.test_worker_start import OPERATION, grok, launch


class LaunchHostTest(unittest.TestCase):
    setUp = served_project

    def start(self, runner, **launch_options):
        return Orca(runner).start_worker(
            worktree="/w", agent="grok", model="grok-4.7", effort="xhigh", brief="/goal Do it.", title="t",
            request="k", run="run_1", account="active", goal_first=True, operation=OPERATION, **launch_options)

    def test_a_receipt_without_a_host_records_the_host_the_terminal_list_gives(self):
        listing = ok({"terminals": [{"handle": "t1", "recordedPaneKey": "p1", "executionHostId": "local"},
                                    {"handle": "t2", "executionHostId": "runtime:other"}]})
        runner = Runner(grok(), launch(), listing, grok(), ok({}))
        self.assertEqual(self.start(runner)["execution_host"], "local")
        argv = runner.calls[2]
        self.assertEqual(argv[1:6], ["terminal", "list", "--worktree", "path:/w", "--limit"])

    def test_a_receipt_without_a_host_records_the_host_of_the_launch_request(self):
        runner = Runner(grok(), launch(), grok(), ok({}))
        self.assertEqual(self.start(runner, launch_host="local")["execution_host"], "local")
        self.assertNotIn(["terminal", "list"], [argv[1:3] for argv in runner.calls])

    def test_the_receipt_host_wins_over_the_request_and_the_listing(self):
        runner = Runner(grok(), launch(host="runtime:a"), grok(), ok({}))
        self.assertEqual(self.start(runner, launch_host="local")["execution_host"], "runtime:a")
