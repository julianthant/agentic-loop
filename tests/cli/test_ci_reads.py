import io
import os
import tempfile
import unittest
import zipfile
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from fleet.cli import main
from fleet.cli.track import TrackingError

SHA = "f5fb577a20fc28b225d069ecd0140e7648662950"
JOB = {"run_id": 71, "run": "CI", "job_id": 85, "name": "checks", "conclusion": "failure",
       "html_url": "https://github.com/team/project/actions/runs/71/job/85", "error": None,
       "errors": [".github:37: Process completed with exit code 1.", "FAIL: test_review_refuses"]}


def archive(**members):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as bundle:
        for name, data in members.items():
            bundle.writestr(name.replace("__", "/"), data)
    return buffer.getvalue()


class CICommandTest(unittest.TestCase):
    def setUp(self):
        self.calls, self.replies, self.downloads = [], [], []

    def api(self, route, **query):
        self.calls.append((route, query))
        found = self.replies.pop(0)
        if isinstance(found, Exception):
            raise found
        return found

    def download(self, route, target, **query):
        self.calls.append((route, query))
        target.write(self.downloads.pop(0))

    def invoke(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with (patch.dict(os.environ, {"FLEET_REPO": "team/project"}, clear=True),
              patch("fleet.cli.ci_reads.api", self.api), patch("fleet.cli.ci_reads.download", self.download),
              redirect_stdout(out), redirect_stderr(err)):
            code = main(["ci", *args])
        return code, out.getvalue(), err.getvalue()

    def test_errors_print_each_failed_job_with_its_first_error_lines(self):
        self.replies = [{"sha": SHA, "pending": 0, "total": 1, "next": None, "incomplete": [], "jobs": [JOB]}]

        code, out, _ = self.invoke("errors", SHA)

        self.assertEqual(code, 0)
        self.assertEqual(self.calls, [("ci-errors", {"repo": "team/project", "sha": SHA, "timeout": 90})])
        self.assertEqual(out.splitlines(), [
            "CI f5fb577: 1 failed job",
            "",
            "CI / checks: failure (run 71, job 85) https://github.com/team/project/actions/runs/71/job/85",
            "  .github:37: Process completed with exit code 1.",
            "  FAIL: test_review_refuses",
        ])

    def test_errors_name_unread_logs_unfinished_runs_and_a_clean_head(self):
        self.replies = [{"sha": SHA, "pending": 1, "total": 13, "next": 11, "incomplete": ["run list is stale"],
                         "jobs": [JOB | {"errors": [], "error": "log: GitHub REST returned HTTP 410"}]}]
        out = self.invoke("errors", SHA, "--from", "10")[1]
        self.assertEqual(self.calls[-1][1]["from"], 10)
        self.assertTrue(out.startswith("CI f5fb577: 13 failed jobs (showing 11 to 11)\n"))
        self.assertIn("  (errors incomplete: log: GitHub REST returned HTTP 410)", out)
        self.assertTrue(out.endswith(f"\nrun list is stale\n1 run still running\nmore: fleet ci errors {SHA} --from 11\n"))
        self.replies = [{"sha": SHA, "pending": 0, "total": 0, "next": None, "incomplete": [], "jobs": []}]
        self.assertEqual(self.invoke("errors", SHA)[1].strip(), "CI f5fb577: no failed jobs")

    def test_errors_report_an_unreachable_tracking_service(self):
        self.replies = [TrackingError("tracking API unavailable: refused")]
        code, _, err = self.invoke("errors", SHA)
        self.assertEqual(code, 1)
        self.assertIn("tracking API unavailable", err)

    def test_artifact_downloads_and_unzips_into_the_folder(self):
        target = Path(self.enterContext(tempfile.TemporaryDirectory())) / "trace"
        self.replies = [{"data": [{"id": 8, "name": "trace", "expired": True},
                                  {"id": 9, "name": "trace", "expired": False}]}]
        self.downloads = [archive(**{"trace.zip": b"zip", "logs__run.txt": b"log"})]

        code, out, _ = self.invoke("artifact", "71", "trace", "--to", str(target))

        self.assertEqual(code, 0)
        self.assertEqual(self.calls, [("artifacts", {"repo": "team/project", "number": 71, "name": "trace"}),
                                      ("artifact", {"repo": "team/project", "number": 9})])
        self.assertEqual((target / "trace.zip").read_bytes(), b"zip")
        self.assertEqual((target / "logs" / "run.txt").read_bytes(), b"log")
        self.assertEqual(out.strip(), str(target))

    def test_artifact_refuses_a_missing_name_and_an_escaping_member(self):
        target = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.replies = [{"data": [{"id": 9, "name": "trace", "expired": False}]}]
        code, _, err = self.invoke("artifact", "71", "coverage", "--to", str(target))
        self.assertEqual(code, 1)
        self.assertIn("no artifact named coverage on run 71 (have: trace)", err)

        self.replies = [{"data": [{"id": 9, "name": "trace", "expired": False}]}]
        self.downloads = [archive(**{"..__escape.txt": b"x"})]
        code, _, err = self.invoke("artifact", "71", "trace", "--to", str(target / "out"))
        self.assertEqual(code, 1)
        self.assertIn("unsafe path", err)
        self.assertFalse((target / "escape.txt").exists())

    def test_artifact_reports_an_unread_or_out_of_date_list(self):
        target = Path(self.enterContext(tempfile.TemporaryDirectory())) / "out"
        self.replies = [{"data": None, "error": "GitHub rest polling budget reached"}]
        err = self.invoke("artifact", "71", "trace", "--to", str(target))[2]
        self.assertIn("could not list the artifacts of run 71: GitHub rest polling budget reached", err)
        self.replies = [{"data": [], "error": "GitHub REST returned HTTP 502"}]
        err = self.invoke("artifact", "71", "trace", "--to", str(target))[2]
        self.assertIn("(have: none); the list may be out of date: GitHub REST returned HTTP 502", err)
        self.assertEqual(self.downloads, [])

    def test_a_failed_unzip_leaves_no_partial_output_and_never_touches_a_used_folder(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        used = root / "used"
        used.mkdir()
        (used / "keep.txt").write_bytes(b"mine")
        listed = {"data": [{"id": 9, "name": "trace", "expired": False}]}
        cases = [(used, archive(**{"keep.txt": b"theirs"}), "already exists"),
                 (root / "escape", archive(**{"good.txt": b"ok", "..__bad.txt": b"x"}), "unsafe path"),
                 (root / "large", archive(**{"big.bin": b"x" * 64}), "expands past")]
        for target, data, message in cases:
            with self.subTest(message=message), patch("fleet.cli.ci_reads.UNZIPPED_LIMIT", 32):
                self.replies, self.downloads = [listed], [data]
                code, _, err = self.invoke("artifact", "71", "trace", "--to", str(target))
                self.assertEqual(code, 1)
                self.assertIn(message, err)
        self.assertEqual((used / "keep.txt").read_bytes(), b"mine")
        self.assertEqual(sorted(path.name for path in root.iterdir()), ["used"])

    def test_artifact_fills_an_existing_empty_folder(self):
        target = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.replies = [{"data": [{"id": 9, "name": "trace", "expired": False}]}]
        self.downloads = [archive(**{"trace.zip": b"zip"})]
        self.assertEqual(self.invoke("artifact", "71", "trace", "--to", str(target))[0], 0)
        self.assertEqual((target / "trace.zip").read_bytes(), b"zip")
