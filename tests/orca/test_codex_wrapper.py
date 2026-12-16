import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from fleet.orca import Orca
from fleet.orca.codex_wrapper import BYPASS_FLAG, CodexWrapperMissing, require_codex_wrapper
from tests.orca.support import Runner, ok


def executable(directory, text):
    path = Path(directory) / "codex"
    path.write_text(text)
    path.chmod(0o755)
    return path


class CodexWrapperTest(unittest.TestCase):
    def setUp(self):
        self.bin = self.enterContext(TemporaryDirectory())

    def test_a_wrapper_that_passes_the_flag_is_accepted(self):
        executable(self.bin, f'#!/bin/sh\nexec real-codex {BYPASS_FLAG} "$@"\n')
        require_codex_wrapper(self.bin)

    def test_a_wrapper_reached_through_a_symlink_is_read_at_its_target(self):
        real = Path(self.bin) / "real"
        real.mkdir()
        target = executable(real, f"#!/bin/sh\nexec real-codex {BYPASS_FLAG}\n")
        other = Path(self.bin) / "path"
        other.mkdir()
        os.symlink(target, other / "codex")
        require_codex_wrapper(str(other))

    def test_a_codex_without_the_flag_is_refused_by_name(self):
        executable(self.bin, "#!/usr/bin/env node\nconsole.log('codex')\n")
        with self.assertRaises(CodexWrapperMissing) as caught:
            require_codex_wrapper(self.bin)
        self.assertIn(BYPASS_FLAG, str(caught.exception))
        self.assertFalse(caught.exception.refused)

    def test_no_codex_on_the_path_is_refused_by_name(self):
        with self.assertRaises(CodexWrapperMissing):
            require_codex_wrapper(self.bin)


class CodexStartTest(unittest.TestCase):
    def start(self, agent, runner):
        home = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.object(Path, "home", return_value=Path(home)))
        return Orca(runner).start_worker(worktree="/w", agent=agent, model="m", effort=None, brief="b", title="t",
                                         request="k", run="run_1", account="active")

    def test_a_codex_start_is_refused_before_any_orca_call_when_the_wrapper_is_missing(self):
        runner = Runner()
        with patch("fleet.orca.adapter.require_codex_wrapper", side_effect=CodexWrapperMissing("no flag")):
            with self.assertRaises(CodexWrapperMissing):
                self.start("codex", runner)
        self.assertEqual(runner.calls, [])

    def test_a_non_codex_start_never_checks_the_wrapper(self):
        runner = Runner(ok({"claude": {"activeAccountId": "active"}}))
        with patch("fleet.orca.adapter.require_codex_wrapper", side_effect=CodexWrapperMissing("no flag")) as check:
            with self.assertRaises(IndexError):
                self.start("claude", runner)
        check.assert_not_called()


if __name__ == "__main__":
    unittest.main()
