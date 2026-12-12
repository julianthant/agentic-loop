import sys
import unittest
from pathlib import Path, PurePosixPath

from tests.architecture import violations_for


class ArchitectureRulesTest(unittest.TestCase):
    def assert_violation(self, rule, path, source):
        self.assertIn(rule, violations_for(PurePosixPath(path), source))

    def test_worker_stops_and_retries_are_confined_to_the_guard(self):
        for source in ('client.stop_worker(d)', 'client.close_terminal(t)', 'client.start_worker(**retry)',
                       'client.call("orchestration", "worker-start", "--retry-request", r)', 'retry = client.start_worker',
                       'client.call("orchestration", "worker-stop", "--dispatch", d)',
                       'client.call("terminal", "close", "--terminal", t)', 'client.call("pane", "kill", t)',
                       'cmd = ("agent", "launch", "--retry-launch", op)', 'close = client.close_terminal'):
            for path in ("fleet/cli/finish.py", "fleet/loop/run/ownership.py", "fleet/orca/failure.py"):
                with self.subTest(path=path, source=source):
                    self.assert_violation("unguarded Orca action", path, source)

    def test_replay_can_only_pass_the_worker_start_to_the_guard(self):
        path = PurePosixPath("fleet/orca/launch.py")
        prefix = "def replay_worker(orca):\n    "
        for source in ("orca.start_worker()", "other(start=orca.start_worker)", "guarded_close(start=orca.start_worker())"):
            self.assert_violation("unguarded Orca action", str(path), prefix + source)
        self.assertEqual([], violations_for(path, prefix + "guarded_close(orca, action='start', start=orca.start_worker)"))

    def test_sqlite_import_requires_store(self):
        self.assert_violation("sqlite owner", "fleet/loop/leases.py", "from sqlite3 import connect")
        self.assertEqual([], violations_for(PurePosixPath("fleet/store/db.py"), "import sqlite3"))

    def test_process_calls_require_an_adapter(self):
        for source in (
            "import subprocess as child\nchild.run([], timeout=5)",
            "from os import system as shell\nshell('true')",
            "import asyncio\nasyncio.create_subprocess_exec('true')",
        ):
            with self.subTest(source=source):
                self.assert_violation("process owner", "fleet/loop/actions.py", source)
                self.assertEqual([], violations_for(PurePosixPath("fleet/orca/client.py"), source))

    def test_blocking_calls_need_a_timeout(self):
        for source in (
            "import subprocess\nsubprocess.run(['git'])",
            "from subprocess import check_output\ncheck_output(['git'])",
            "from urllib.request import urlopen\nurlopen('http://x')",
            "import http.client\nhttp.client.HTTPConnection('x')",
            "child = make()\nchild.communicate()",
        ):
            with self.subTest(source=source):
                self.assert_violation("unbounded call", "fleet/orca/client.py", source)
        for source in (
            "import subprocess\nsubprocess.run(['git'], timeout=5)",
            "from urllib.request import urlopen\nurlopen('http://x', timeout=5)",
        ):
            with self.subTest(source=source):
                self.assertEqual([], violations_for(PurePosixPath("fleet/orca/client.py"), source))
        self.assertEqual(["process owner"], violations_for(PurePosixPath("tests/helper.py"),
                                                          "import subprocess\nsubprocess.run([])"))

    def test_file_over_400_lines(self):
        self.assert_violation("file size", "docs/design.md", "rule\n" * 401)
        self.assertEqual([], violations_for(PurePosixPath("docs/design.md"), "rule\n" * 400))

    def test_project_name_in_a_file(self):
        self.assert_violation("project name", "fleet/loop/config.py", "HR_" + "RELAY")

    def test_project_name_in_a_filename(self):
        self.assert_violation("project name", "docs/dot-" + "agents.md", "")

    def test_email(self):
        self.assert_violation("email", "web/config.json", "name" + "@" + "example.org")

    def test_home_directory_path(self):
        for source in ("/" + "Users/example/private", "/" + "home/example/private", "~" + "/private", "/" + "root/private"):
            with self.subTest(source=source):
                self.assert_violation("home directory path", "docs/example.md", source)

    def test_terminal_handle(self):
        handle = "term" + "_01234567-89ab-cdef-0123-456789abcdef"
        self.assert_violation("terminal handle", ".github/pull_request_template.md", handle)


def check_repository(paths):
    failed = False
    for name in paths:
        path = Path(name)
        if path.is_symlink():
            source = path.readlink().as_posix()
        else:
            source = path.read_text(encoding="utf-8", errors="replace")
        for violation in violations_for(PurePosixPath(name), source):
            print(f"{name}: {violation}", file=sys.stderr)
            failed = True
    return not failed


if __name__ == "__main__":
    paths = [name.decode("utf-8") for name in sys.stdin.buffer.read().split(b"\0") if name]
    if not paths:
        sys.exit("Run the architecture check with git ls-files -z on standard input.")
    tests_passed = unittest.main(exit=False).result.wasSuccessful()
    repository_passed = check_repository(paths)
    sys.exit(0 if tests_passed and repository_passed else 1)
