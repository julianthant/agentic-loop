import os

from tests.loop.run.test_full_suite import RunnerFixture

SUITE = """import json, os, sys
from pathlib import Path
mask = os.umask(0)
os.umask(mask)
created = Path(os.environ["GO_FILE"]).with_name("created")
created.mkdir()
print("modes", oct(mask), *(oct(Path(path).stat().st_mode & 0o777) for path in (".", "suite.py", "tests", created)))
Path(os.environ["FLEET_RESULT_FILE"]).write_text(json.dumps({"files": [{"path": "tests/a.py", "status": "pass",
                                                                        "error": None}]}))
"""


class FullSuiteModesTest(RunnerFixture):
    def test_the_command_runs_without_group_or_other_write_access(self):
        checkout = self.dir / "checkout"
        (checkout / ".git" / "info" / "exclude").write_text("outside\n")
        outside = self.dir / "shared"
        outside.write_text("")
        outside.chmod(0o666)
        (checkout / "outside").symlink_to(outside)
        (self.origin / "suite.py").write_text(SUITE)
        (self.origin / "tests").mkdir()
        (self.origin / "tests" / "a.py").write_text("")
        sha, _ = self.commit("modes")
        self.git(checkout, "fetch", "-q", "origin")
        self.git(checkout, "checkout", "-q", "--detach", sha)
        for path in (checkout, checkout / "suite.py", checkout / "tests"):
            path.chmod(0o777 if path.is_dir() else 0o666)
        self.addCleanup(os.umask, os.umask(0o002))
        run = self.run_until(1)
        self.assertEqual(run["outcome"], "pass", run["reason"])
        self.assertIn("modes 0o22 0o755 0o644 0o755 0o755\n", self.cli("log")[1])
        self.assertEqual(outside.stat().st_mode & 0o777, 0o666)
