from unittest import TestCase

from tests.tracking.api import test_cli


class ServeRepetitionsTest(TestCase):
    def test_serve_passes_50_consecutive_runs(self):
        for run in range(1, 51):
            test = test_cli.ServeCommandTest("test_serve_loads_checkout_roots_and_runs_the_tracking_service")
            result = test.run()
            self.assertTrue(result.wasSuccessful(), (run, result.errors, result.failures))
            print(f"Serve CLI repetition {run}/50 passed", flush=True)
