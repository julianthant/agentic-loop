from unittest import TestCase
from unittest.mock import patch

from fleet.orca import Orca
from tests.orca.support import PairedRunner


class PairedTransportTest(TestCase):
    def pasted_command(self):
        runner = PairedRunner((0, "result"))
        self.assertEqual(Orca(runner, environment="paired-host").terminal_output(["cmd"], 10), (0, "result"))
        [create] = [argv for argv in runner.calls if argv[1:3] == ["terminal", "create"]]
        return create[create.index("--command") + 1]

    def test_the_paired_transport_command_is_one_physical_line(self):
        self.assertNotIn("\n", self.pasted_command())
        with patch("fleet.orca.adapter.repr", create=True, side_effect=lambda source: source):
            self.assertIn("\n", self.pasted_command())
