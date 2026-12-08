import io
import os
from contextlib import redirect_stderr
from unittest import TestCase
from unittest.mock import patch

from fleet.cli import main


class TestSlotCommandTest(TestCase):
    def test_take_redirects_coders_to_ci_with_or_without_legacy_options(self):
        for options in ([], ["--host", "wsl", "--repo", "team/project", "--issue", "7"]):
            with self.subTest(options=options), patch.dict(os.environ, {}, clear=True):
                with redirect_stderr(io.StringIO()) as error:
                    result = main(["test-slot", "take", *options])
                self.assertEqual(result, 75)
                self.assertEqual(error.getvalue().strip(), "WSL runs only the full-suite runner; run checks in CI")

    def test_release_is_a_noop_with_or_without_legacy_options(self):
        for options in ([], ["--repo", "team/project", "--issue", "7"]):
            with self.subTest(options=options), patch.dict(os.environ, {}, clear=True):
                self.assertEqual(main(["test-slot", "release", *options]), 0)
