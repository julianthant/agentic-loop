import base64
import json
import random
import string
from unittest import TestCase
from unittest.mock import patch

from fleet.loop.run.full_suite import HOST_SCRIPT
from fleet.orca import Orca, OrcaError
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

    def large_output(self, size=60_000):
        return "".join(random.Random(7).choices(string.ascii_letters + string.digits, k=size))

    def test_a_receipt_longer_than_the_read_preview_is_read_from_its_start(self):
        output = self.large_output()
        runner = PairedRunner((0, output), preview=400)
        self.assertEqual(Orca(runner, environment="paired-host").terminal_output(["cmd"], 10), (0, output))
        reads = [argv for argv in runner.calls if argv[1:3] == ["terminal", "read"]]
        self.assertEqual(reads[1][reads[1].index("--cursor") + 1], "0")
        self.assertGreater(len(reads), 2)

    def test_a_corrupt_receipt_read_from_its_start_still_fails_its_digest(self):
        runner = PairedRunner((0, self.large_output()), preview=400, corrupt=True)
        with self.assertRaisesRegex(OrcaError, "incomplete command output"):
            Orca(runner, environment="paired-host").terminal_output(["cmd"], 10)

    def test_a_receipt_longer_than_the_retained_output_is_incomplete(self):
        runner = PairedRunner((0, self.large_output(200_000)), preview=400)
        with self.assertRaisesRegex(OrcaError, "incomplete command output"):
            Orca(runner, environment="paired-host").terminal_output(["cmd"], 10)

    def test_a_full_runner_page_fits_the_retained_output(self):
        scope = {"__name__": "host"}
        exec(HOST_SCRIPT.split("\ndef read(")[0], scope)
        page = random.Random(7).randbytes(scope["PAGE_BYTES"])
        reply = json.dumps({"data": base64.b64encode(page).decode(), "next": scope["PAGE_BYTES"]}) + "\n"
        runner = PairedRunner((0, reply), preview=400)
        self.assertEqual(Orca(runner, environment="paired-host").terminal_output(["cmd"], 10), (0, reply))
