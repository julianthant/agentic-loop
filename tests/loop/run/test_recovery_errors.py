from unittest.mock import patch

from fleet.loop.run import rounds
from fleet.loop.run.custody import conflict_launch
from fleet.orca.adapter import retry_id

from .test_landing import LandingCase
from .test_launch_custody import RecoveredLaunchTest


class RecoveryErrorTest(LandingCase):
    queue_conflict = RecoveredLaunchTest.queue_conflict
    lose = RecoveredLaunchTest.lose
    store_worker_receipt = RecoveredLaunchTest.store_worker_receipt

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
