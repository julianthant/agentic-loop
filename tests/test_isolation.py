import os
import pwd
import tempfile
from pathlib import Path
from unittest import TestCase

from fleet.orca.custody import host_lock


class IsolationTest(TestCase):
    def test_host_locks_stay_out_of_the_account_home(self):
        account = Path(pwd.getpwuid(os.getuid()).pw_dir) / ".local/state/agentic-loop"
        name = f"isolation-probe-{os.getpid()}"
        self.addCleanup((account / f"{name}.lock").unlink, missing_ok=True)
        with host_lock(name):
            self.assertFalse((account / f"{name}.lock").exists())
            self.assertTrue((Path.home() / ".local/state/agentic-loop" / f"{name}.lock").exists())

    def test_temporary_paths_are_already_resolved(self):
        with tempfile.TemporaryDirectory() as folder:
            self.assertEqual(folder, str(Path(folder).resolve()))
