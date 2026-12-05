import io
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from fleet.cli import main


class FleetCommandTest(unittest.TestCase):
    def test_status_prints_the_version(self):
        output = io.StringIO()
        with redirect_stdout(output):
            result = main(["status"])

        self.assertEqual(result, 0)
        version = (Path(__file__).resolve().parents[1] / "VERSION").read_text().strip()
        self.assertEqual(output.getvalue(), f"fleet {version}\n")

    def test_version_option_exits_successfully(self):
        output = io.StringIO()
        with redirect_stdout(output), self.assertRaises(SystemExit) as raised:
            main(["--version"])

        self.assertEqual(raised.exception.code, 0)
        version = (Path(__file__).resolve().parents[1] / "VERSION").read_text().strip()
        self.assertEqual(output.getvalue(), f"fleet {version}\n")
