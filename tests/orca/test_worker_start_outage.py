import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from fleet.orca import Orca, OrcaError
from tests.orca.support import Runner, ok
from tests.orca.test_worker_start import DISCOVERY_SCREEN, STOPPED, active, unobserved_start


class WorkerStartOutageTest(unittest.TestCase):
    def start(self, runner):
        home = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.object(Path, "home", return_value=Path(home)))
        return Orca(runner).start_worker(worktree="/w", agent="codex", model="sol", effort=None, brief="b", title="t",
                                         request="k", run="run_1", account="active")

    def test_a_second_confirmed_discovery_timeout_carries_its_diagnostic(self):
        runner = Runner(active(), unobserved_start(), DISCOVERY_SCREEN, ok(STOPPED),
                        unobserved_start("second-dispatch", "second-pane"), DISCOVERY_SCREEN,
                        ok(STOPPED | {"dispatchId": "second-dispatch"}))
        with patch("time.sleep"), self.assertRaises(OrcaError) as caught:
            self.start(runner)
        self.assertTrue(caught.exception.refused)
        self.assertEqual(getattr(caught.exception, "provider_diagnostic", None),
                         "account/read failed: workspace routing discovery timed out (code -32603)")
        from fleet.accounts.usage import launch_outage
        self.assertEqual(launch_outage(caught.exception), "discovery timed out")
