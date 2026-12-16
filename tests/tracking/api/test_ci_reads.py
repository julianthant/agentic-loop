import io
import zipfile
from email.message import Message
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from unittest import TestCase
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import urlopen

from fleet.tracking.api import Project, Tracking, make_server
from fleet.tracking.api.ci_errors import encode
from fleet.tracking.poller import GitHubTransport, Poller, Response
from fleet.tracking.poller import Sample
from tests.tracking.api import test_api

REPO = "team/project"
ROOT = f"/repos/{REPO}"
SHA = "f5fb577a20fc28b225d069ecd0140e7648662950"
RUN = {"id": 71, "name": "CI", "head_sha": SHA, "status": "completed", "conclusion": "failure",
       "run_attempt": 1, "html_url": f"https://github.com/{REPO}/actions/runs/71"}
JOBS = [
    {"id": 84, "name": "web", "status": "completed", "conclusion": "success"},
    {"id": 85, "name": "checks", "status": "completed", "conclusion": "failure",
     "html_url": f"https://github.com/{REPO}/actions/runs/71/job/85"},
]
ANNOTATIONS = [
    {"path": ".github", "start_line": 2, "annotation_level": "warning", "title": "",
     "message": "Node.js 20 is deprecated.", "raw_details": ""},
    {"path": ".github", "start_line": 37, "annotation_level": "failure", "title": "",
     "message": "Process completed with exit code 1.", "raw_details": ""},
]
LOG = [
    "2026-12-07T00:09:51.1675458Z ....fleet serve: watch_loop: open_terminal failed",
    "2026-12-07T00:09:51.2306714Z fleet serve: watch_loop: call failed",
    "2026-12-07T00:09:51.3626883Z FAIL: test_review_refuses (tests.cli.test_review.ReviewCommandTest.test_review_refuses)",
    "2026-12-07T00:09:51.3628174Z Traceback (most recent call last):",
    "2026-12-07T00:09:51.3634789Z AssertionError: 'outside task CI coverage' not found in 'no ci.yml run'",
    "2026-12-07T00:09:51.3636079Z FAILED (failures=1)",
    "2026-12-07T00:09:51.3917043Z ##[error]Process completed with exit code 1.",
]


def reply(body, code=200, location=None):
    response = BytesIO(body)
    response.code = code
    response.headers = Message()
    if location:
        response.headers["Location"] = location
    return response


class CIReadsTest(TestCase):
    request = test_api.TrackingHTTPTest.request

    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        with patch("fleet.tracking.poller.transport.build_opener") as build_opener:
            transport = GitHubTransport("fixture-token")
            self.opener = build_opener.return_value
        self.rest = self.enterContext(patch.object(transport, "rest"))
        self.poller = Poller([{"repository": REPO, "board": 1}], transport, clock=lambda: 100)
        self.poller._projects[REPO].publish(runs=Sample({71: RUN, 72: RUN | {"id": 72, "head_sha": "b" * 40}}, 100))
        server = make_server(("127.0.0.1", 0), Tracking({REPO: Project(Path(directory.name) / "project.sqlite3")},
                                                       self.poller))
        self.addCleanup(server.server_close)
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.url = f"http://127.0.0.1:{server.server_port}"

    def test_ci_errors_list_annotations_then_error_lines_then_test_failures_for_each_failed_job(self):
        self.rest.side_effect = [
            Response(200, {}, {"workflow_runs": [RUN]}), Response(200, {}, RUN), Response(200, {}, {"jobs": JOBS}),
            Response(200, {}, ANNOTATIONS),
        ]
        self.opener.open.side_effect = [reply("\n".join(LOG).encode())]

        status, report = self.request(f"/api/ci-errors?repo={REPO}&sha={SHA[:7]}")

        self.assertEqual(status, 200)
        self.assertEqual({key: report[key] for key in ("sha", "pending", "next", "incomplete")},
                         {"sha": SHA, "pending": 0, "next": None, "incomplete": []})
        [job] = report["jobs"]
        self.assertEqual({key: job[key] for key in ("run_id", "run", "job_id", "name", "conclusion", "error")},
                         {"run_id": 71, "run": "CI", "job_id": 85, "name": "checks", "conclusion": "failure",
                          "error": None})
        self.assertEqual(job["errors"], [
            ".github:37: Process completed with exit code 1.",
            "FAIL: test_review_refuses (tests.cli.test_review.ReviewCommandTest.test_review_refuses)",
            "Traceback (most recent call last):",
            "AssertionError: 'outside task CI coverage' not found in 'no ci.yml run'",
            "FAILED (failures=1)",
            "....fleet serve: watch_loop: open_terminal failed",
            "fleet serve: watch_loop: call failed",
        ])
        self.assertEqual([call.args[0] for call in self.rest.call_args_list], [
            f"{ROOT}/actions/runs?per_page=100&page=1&head_sha={SHA}", f"{ROOT}/actions/runs/71", f"{ROOT}/actions/runs/71/attempts/1/jobs?per_page=100&page=1",
            f"{ROOT}/check-runs/85/annotations?per_page=100&page=1",
        ])

    def test_ci_errors_are_bounded_per_job_and_per_line(self):
        self.rest.side_effect = [
            Response(200, {}, {"workflow_runs": [RUN]}),
            Response(200, {}, RUN), Response(200, {}, {"jobs": JOBS}), Response(200, {}, []),
        ]
        self.opener.open.side_effect = [reply("\n".join(f"FAIL: case {i} " + "x" * 900 for i in range(60)).encode())]

        [job] = self.request(f"/api/ci-errors?repo={REPO}&sha={SHA}")[1]["jobs"]

        self.assertEqual(len(job["errors"]), 20)
        self.assertTrue(all(len(line) <= 300 for line in job["errors"]))
        self.assertTrue(job["errors"][0].startswith("FAIL: case 0 "))

    def test_ci_errors_report_unfinished_runs_and_reject_a_bad_sha(self):
        self.rest.side_effect = [Response(200, {}, {"workflow_runs": [RUN | {"status": "in_progress",
                                                                            "conclusion": None}]})]
        report = self.request(f"/api/ci-errors?repo={REPO}&sha={SHA[:7]}")[1]
        self.assertEqual((report["pending"], report["next"], report["jobs"]), (1, None, []))
        other = encode({"sha": "b" * 40, "done": [], "at": []})
        for query in ("sha=xyz", "", f"sha={SHA}&cursor=x", f"sha={SHA}&cursor=e30", f"sha={SHA}&cursor={other}"):
            self.assertEqual(self.request(f"/api/ci-errors?repo={REPO}&{query}".rstrip("&"))[0], 400)
        self.assertEqual(self.rest.call_count, 1)

    def test_a_full_sha_outside_the_recent_runs_is_read_on_demand(self):
        old = RUN | {"id": 5, "head_sha": "c" * 40}
        self.rest.side_effect = [Response(200, {}, {"workflow_runs": [old]}), Response(200, {}, old),
                                 Response(200, {}, {"jobs": JOBS}), Response(200, {}, [])]
        self.opener.open.side_effect = [reply(b"FAIL: old case")]

        report = self.request(f"/api/ci-errors?repo={REPO}&sha={'c' * 40}")[1]

        self.assertEqual([(job["run_id"], job["errors"]) for job in report["jobs"]], [(5, ["FAIL: old case"])])
        self.assertEqual(self.rest.call_args_list[0].args[0],
                         f"{ROOT}/actions/runs?per_page=100&page=1&head_sha={'c' * 40}")
        self.rest.side_effect = None
        self.rest.return_value = Response(404, {}, {"message": "Not Found"})
        self.assertEqual(self.request(f"/api/ci-errors?repo={REPO}&sha={'d' * 7}")[1]["incomplete"],
                         ["no commit ddddddd in the repository"])
        self.assertEqual(self.rest.call_args.args[0], f"{ROOT}/commits/ddddddd")

    def test_a_bare_test_failure_survives_repeated_annotation_errors(self):
        log = "\n".join(["2026-12-07T00:09:51.3917043Z ##[error]Process completed with exit code 1."] * 45
                        + ["2026-12-07T00:09:52.0000000Z  FAIL  tests/unit.test.ts"])
        self.rest.side_effect = [Response(200, {}, {"workflow_runs": [RUN]}), Response(200, {}, RUN), Response(200, {}, {"jobs": JOBS}),
                                 Response(200, {}, ANNOTATIONS)]
        self.opener.open.side_effect = [reply(log.encode())]

        [job] = self.request(f"/api/ci-errors?repo={REPO}&sha={SHA[:7]}")[1]["jobs"]

        self.assertEqual(job["errors"], [".github:37: Process completed with exit code 1.", " FAIL  tests/unit.test.ts"])

    def test_annotations_read_later_pages_until_a_failure_is_found(self):
        warnings = [ANNOTATIONS[0]] * 100
        self.rest.side_effect = [Response(200, {}, {"workflow_runs": [RUN]}), Response(200, {}, RUN), Response(200, {}, {"jobs": JOBS}),
                                 Response(200, {}, warnings), Response(200, {}, [ANNOTATIONS[1]])]
        self.opener.open.side_effect = [reply(b"")]

        [job] = self.request(f"/api/ci-errors?repo={REPO}&sha={SHA[:7]}")[1]["jobs"]

        self.assertEqual(job["errors"], [".github:37: Process completed with exit code 1."])
        self.assertEqual(self.rest.call_args.args[0], f"{ROOT}/check-runs/85/annotations?per_page=100&page=2")

    def test_repeats_within_a_priority_do_not_crowd_out_a_distinct_error(self):
        repeated = {"annotation_level": "failure", "message": "Process completed with exit code 1.", "path": "a"}
        log = ["##[error]Process completed with exit code 1."] * 45 + ["##[error]Disk quota exceeded"]
        self.rest.side_effect = [Response(200, {}, {"workflow_runs": [RUN]}), Response(200, {}, RUN), Response(200, {}, {"jobs": JOBS}),
                                 Response(200, {}, [repeated] * 60 + [repeated | {"message": "Lint failed"}])]
        self.opener.open.side_effect = [reply("\n".join(log).encode())]

        [job] = self.request(f"/api/ci-errors?repo={REPO}&sha={SHA}")[1]["jobs"]

        self.assertEqual(job["errors"], ["a:None: Process completed with exit code 1.", "a:None: Lint failed",
                                         "##[error]Disk quota exceeded"])

    def test_a_log_past_the_byte_cap_is_reported_and_the_legacy_route_returns_early(self):
        self.rest.side_effect = [Response(200, {}, {"workflow_runs": [RUN]}), Response(200, {}, RUN), Response(200, {}, {"jobs": JOBS}),
                                 Response(200, {}, [])]
        self.opener.open.side_effect = [reply(b"FAIL: first\n" + b"noise\n" * 40 + b"FAIL: late\n")]
        with patch("fleet.tracking.poller.transport.LOG_LIMIT", 64):
            report = self.request(f"/api/ci-errors?repo={REPO}&sha={SHA}")[1]
        [job] = report["jobs"]
        self.assertEqual(job["errors"], ["FAIL: first"])
        self.assertIn("log longer than", job["error"])
        self.assertIn("job 85: log: log longer than", report["incomplete"][0])

        broken = reply(b"".join(b"FAIL: case %d\n" % number for number in range(50)))
        reads = iter([broken.getvalue()])

        def read1(size):
            for chunk in reads:
                return chunk
            raise ConnectionResetError

        broken.read1 = read1
        self.opener.open.side_effect = [broken]
        status, sample = self.request(f"/api/job-errors?repo={REPO}&number=86")
        self.assertEqual((status, len(sample["data"]), sample["error"], sample["incomplete"]), (200, 40, None, None))

    def test_a_cursor_keeps_an_unread_run_for_the_next_reply(self):
        earlier = RUN | {"id": 70}
        self.rest.side_effect = [Response(200, {}, {"workflow_runs": [earlier, RUN]}),
                                 Response(200, {}, earlier), Response(403, {}, None),
                                 Response(200, {}, RUN), Response(200, {}, {"jobs": JOBS}), Response(200, {}, []),
                                 Response(200, {}, earlier), Response(200, {}, {"jobs": [JOBS[1] | {"id": 60}]}),
                                 Response(200, {}, [])]
        self.opener.open.side_effect = [reply(b"FAIL: later run"), reply(b"FAIL: earlier run")]

        first = self.request(f"/api/ci-errors?repo={REPO}&sha={SHA}")[1]
        second = self.request(f"/api/ci-errors?repo={REPO}&sha={SHA[:7]}&cursor={first['next']}")[1]

        self.assertEqual([job["job_id"] for job in first["jobs"]], [85])
        self.assertIn("jobs of run 70 unread: GitHub REST returned HTTP 403", first["incomplete"][0])
        self.assertEqual([(job["job_id"], job["errors"]) for job in second["jobs"]], [(60, ["FAIL: earlier run"])])
        self.assertIsNone(second["next"])

    def test_artifacts_list_a_runs_artifacts(self):
        artifact = {"id": 9, "name": "trace", "size_in_bytes": 120, "expired": False}
        self.rest.side_effect = [Response(200, {}, {"total_count": 1, "artifacts": [artifact]})]

        status, sample = self.request(f"/api/artifacts?repo={REPO}&number=71")

        self.assertEqual((status, sample["data"]), (200, {"artifacts": [artifact]}))
        self.assertEqual(self.rest.call_args.args[0], f"{ROOT}/actions/runs/71/artifacts?per_page=100&page=1")

    def test_artifacts_filter_by_name_and_read_later_pages(self):
        artifact = {"id": 9, "name": "trace", "expired": False}
        self.rest.side_effect = [Response(200, {}, {"artifacts": [artifact]}),
                                 Response(200, {}, {"artifacts": [artifact | {"name": "other"}] * 100}),
                                 Response(200, {}, {"artifacts": [artifact]})]

        named = self.request(f"/api/artifacts?repo={REPO}&number=71&name=trace")[1]
        listed = self.request(f"/api/artifacts?repo={REPO}&number=72")[1]

        self.assertEqual(named["data"], {"artifacts": [artifact]})
        self.assertEqual(len(listed["data"]["artifacts"]), 101)
        self.assertEqual([call.args[0] for call in self.rest.call_args_list], [
            f"{ROOT}/actions/runs/71/artifacts?per_page=100&page=1&name=trace",
            f"{ROOT}/actions/runs/72/artifacts?per_page=100&page=1",
            f"{ROOT}/actions/runs/72/artifacts?per_page=100&page=2",
        ])

    def test_artifact_download_follows_the_signed_url_without_the_token(self):
        signed = "https://productionresultssa0.blob.core.windows.net/actions-results/trace.zip?sig=fixture"
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w") as bundle:
            bundle.writestr("trace.zip", b"trace bytes")
        self.opener.open.side_effect = [reply(b"", 302, signed), reply(archive.getvalue())]

        with urlopen(f"{self.url}/api/artifact?repo={REPO}&number=9", timeout=2) as response:
            self.assertEqual(response.headers["Content-Type"], "application/zip")
            body = response.read()

        self.assertEqual(body, archive.getvalue())
        api, download = [call.args[0] for call in self.opener.open.call_args_list]
        self.assertEqual(api.full_url, f"https://api.github.com{ROOT}/actions/artifacts/9/zip")
        self.assertEqual(download.full_url, signed)
        self.assertIsNone(download.get_header("Authorization"))

    def test_artifact_download_refuses_an_unknown_artifact_and_an_untrusted_redirect(self):
        self.opener.open.side_effect = [
            reply(b'{"message":"Not Found"}', 404),
            reply(b"", 302, "https://attacker.example/trace.zip"),
        ]
        for expected in (404, 503):
            with self.subTest(expected=expected), self.assertRaises(HTTPError) as caught:
                urlopen(f"{self.url}/api/artifact?repo={REPO}&number=9", timeout=2)
            self.assertEqual(caught.exception.code, expected)
            caught.exception.close()

    def test_fresh_commit_runs_bypass_a_reusable_completed_sample(self):
        self.rest.side_effect = [Response(200, {}, {"workflow_runs": [RUN]})] * 3
        for path in ("", "", "&fresh=1"):
            self.assertEqual(self.request(f"/api/runs?repo={REPO}&sha={SHA}{path}")[0], 200)
        self.assertEqual(self.rest.call_count, 2)
