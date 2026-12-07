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
        self.replies = [{"sha": SHA, "pending": 0, "next": None, "incomplete": [], "jobs": [JOB]}]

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

    def test_errors_name_unread_logs_unfinished_runs_a_continuation_and_a_clean_head(self):
        self.replies = [{"sha": SHA, "pending": 1, "next": "eyJuZXh0Ijp0cnVlfQ", "incomplete": ["run list is stale"],
                         "jobs": [JOB | {"errors": [], "error": "log: GitHub REST returned HTTP 410"}]}]
        out = self.invoke("errors", SHA[:7], "--from", "eyJhdCI6bnVsbH0")[1]
        self.assertEqual(self.calls[-1][1]["cursor"], "eyJhdCI6bnVsbH0")
        self.assertTrue(out.startswith("CI f5fb577: 1 failed job (continued)\n"))
        self.assertIn("  (errors incomplete: log: GitHub REST returned HTTP 410)", out)
        self.assertTrue(out.endswith(
            f"\nrun list is stale\n1 run still running\nmore: fleet ci errors {SHA} --from eyJuZXh0Ijp0cnVlfQ\n"))
        self.replies = [{"sha": SHA, "pending": 0, "next": None, "incomplete": [], "jobs": []}]
        self.assertEqual(self.invoke("errors", SHA)[1].strip(), "CI f5fb577: no failed jobs")

    def test_errors_report_an_unreachable_tracking_service(self):
        self.replies = [TrackingError("tracking API unavailable: refused")]
        code, _, err = self.invoke("errors", SHA)
        self.assertEqual(code, 1)
        self.assertIn("tracking API unavailable", err)

    def listed(self, *rows, error=None):
        return {"data": {"artifacts": list(rows)}, "error": error}

    def test_artifact_downloads_and_unzips_into_a_new_folder(self):
        target = Path(self.enterContext(tempfile.TemporaryDirectory())) / "trace"
        self.replies = [self.listed({"id": 8, "name": "trace", "expired": True},
                                    {"id": 9, "name": "trace", "expired": False})]
        self.downloads = [archive(**{"trace.zip": b"zip", "logs__run.txt": b"log"})]

        code, out, err = self.invoke("artifact", "71", "trace", "--to", str(target))

        self.assertEqual((code, err), (0, ""))
        self.assertEqual(self.calls, [("artifacts", {"repo": "team/project", "number": 71, "name": "trace"}),
                                      ("artifact", {"repo": "team/project", "number": 9})])
        self.assertEqual((target / "trace.zip").read_bytes(), b"zip")
        self.assertEqual((target / "logs" / "run.txt").read_bytes(), b"log")
        self.assertEqual(out.strip(), str(target))

    def test_artifact_names_a_missing_or_expired_artifact(self):
        target = Path(self.enterContext(tempfile.TemporaryDirectory())) / "out"
        self.replies = [self.listed()]
        self.assertIn("no unexpired artifact named coverage on run 71: none",
                      self.invoke("artifact", "71", "coverage", "--to", str(target))[2])
        self.replies = [self.listed({"id": 8, "name": "coverage", "expired": True})]
        self.assertIn("no unexpired artifact named coverage on run 71: only expired ones (1)",
                      self.invoke("artifact", "71", "coverage", "--to", str(target))[2])

    def test_artifact_reports_an_unread_list_and_warns_when_it_uses_an_earlier_one(self):
        target = Path(self.enterContext(tempfile.TemporaryDirectory())) / "out"
        self.replies = [{"data": None, "error": "GitHub rest polling budget reached"}]
        err = self.invoke("artifact", "71", "trace", "--to", str(target))[2]
        self.assertIn("could not list the artifacts of run 71: GitHub rest polling budget reached", err)

        self.replies = [self.listed({"id": 9, "name": "trace", "expired": False},
                                    error="GitHub REST returned HTTP 502")]
        self.downloads = [archive(**{"trace.zip": b"zip"})]
        code, _, err = self.invoke("artifact", "71", "trace", "--to", str(target))
        self.assertEqual(code, 0)
        self.assertIn("warning: the artifact list could not be refreshed and is from an earlier read: "
                      "GitHub REST returned HTTP 502", err)

    def test_a_failed_unzip_leaves_no_output_and_never_touches_an_existing_folder(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        used, empty = root / "used", root / "empty"
        used.mkdir()
        empty.mkdir()
        (used / "keep.txt").write_bytes(b"mine")
        cases = [(used, archive(**{"keep.txt": b"theirs"}), "already exists"),
                 (empty, archive(**{"keep.txt": b"theirs"}), "already exists"),
                 (root / "escape", archive(**{"good.txt": b"ok", "..__bad.txt": b"x"}), "unsafe path"),
                 (root / "large", archive(**{"big.bin": b"x" * 64}), "expands past")]
        for target, data, message in cases:
            with self.subTest(message=message), patch("fleet.cli.ci_reads.UNZIPPED_LIMIT", 32):
                self.replies, self.downloads = [self.listed({"id": 9, "name": "trace", "expired": False})], [data]
                code, _, err = self.invoke("artifact", "71", "trace", "--to", str(target))
                self.assertEqual(code, 1)
                self.assertIn(message, err)
        self.assertEqual((used / "keep.txt").read_bytes(), b"mine")
        self.assertEqual(sorted(path.name for path in root.iterdir()), ["empty", "used"])
        self.assertEqual(list(empty.iterdir()), [])

    def test_a_folder_that_appears_during_the_download_is_never_replaced(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        target = root / "out"

        def racing(route, file, **query):
            target.mkdir()
            (target / "theirs.txt").write_bytes(b"theirs")
            file.write(archive(**{"trace.zip": b"zip"}))

        self.replies = [self.listed({"id": 9, "name": "trace", "expired": False})]
        with patch.object(self, "download", racing):
            code, _, err = self.invoke("artifact", "71", "trace", "--to", str(target))
        self.assertEqual(code, 1)
        self.assertIn("already exists", err)
        self.assertEqual([path.name for path in target.iterdir()], ["theirs.txt"])
