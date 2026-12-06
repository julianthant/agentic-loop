from email.message import Message
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from unittest import TestCase
from unittest.mock import patch

from fleet.tracking.api import Project, Tracking, make_server
from fleet.tracking.poller import GitHubTransport, Poller, Response
from tests.tracking.api import test_api

REPO = "team/project"
ROOT = f"/repos/{REPO}"
RUN = f"{ROOT}/actions/runs/71"
JOBS = f"{RUN}/attempts/2/jobs"
SHA = "a" * 40
JOB_URL = f"https://github.com/{REPO}/actions/runs/71/job/85"
FAILED_JOB = {"id": 85, "name": "checks", "status": "completed", "conclusion": "failure"}


class JobReadsTest(TestCase):
    request = test_api.TrackingHTTPTest.request

    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        with patch("fleet.tracking.poller.transport.build_opener") as build_opener:
            transport = GitHubTransport("fixture-token")
            self.opener = build_opener.return_value
        self.rest = self.enterContext(patch.object(transport, "rest"))
        self.now = 100
        self.poller = Poller([{"repository": REPO, "board": 1}], transport, clock=lambda: self.now)
        server = make_server(("127.0.0.1", 0), Tracking({REPO: Project(Path(directory.name) / "project.sqlite3")},
                                                       self.poller))
        self.addCleanup(server.server_close)
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.url = f"http://127.0.0.1:{server.server_port}"

    def test_jobs_502_retries_with_smaller_pages(self):
        passing = [{"id": number, "conclusion": "success"} for number in range(100, 130)]
        self.rest.side_effect = [
            Response(200, {}, {"id": 71, "run_attempt": 2, "head_sha": SHA}),
            Response(502, {}, None),
            Response(200, {}, {"jobs": passing}),
            Response(200, {}, {"jobs": [FAILED_JOB]}),
        ]

        status, sample = self.request(f"/api/jobs?repo={REPO}&number=71")

        self.assertEqual(status, 200)
        self.assertEqual(sample["data"], passing + [FAILED_JOB])
        self.assertFalse(sample["stale"])
        self.assertEqual([call.args[0] for call in self.rest.call_args_list], [
            RUN, f"{JOBS}?per_page=100&page=1", f"{JOBS}?per_page=30&page=1", f"{JOBS}?per_page=30&page=2",
        ])

    def test_both_jobs_reads_502_use_only_actions_checks_for_this_run(self):
        self.rest.side_effect = [
            Response(200, {}, {"id": 71, "run_attempt": 2, "head_sha": SHA}),
            Response(502, {}, None),
            Response(503, {}, None),
            Response(200, {}, {"check_runs": [
                FAILED_JOB | {"id": 90, "details_url": JOB_URL},
                FAILED_JOB | {"details_url": JOB_URL.replace("/runs/71/", "/runs/72/")},
                FAILED_JOB | {"details_url": "https://checks.example.org/job/3"},
            ]}),
        ]

        status, sample = self.request(f"/api/jobs?repo={REPO}&number=71")

        self.assertEqual(status, 200)
        [job] = sample["data"]
        self.assertEqual({key: job[key] for key in FAILED_JOB}, FAILED_JOB)
        self.assertEqual(job["html_url"], JOB_URL)
        self.assertEqual(self.rest.call_args.args[0], f"{ROOT}/commits/{SHA}/check-runs?per_page=100&page=1&filter=latest")

    def test_job_errors_filter_follow_signed_download_and_cache(self):
        download_url = "https://fixture.blob.core.windows.net/logs/job?signature=fixture"
        redirect = BytesIO()
        redirect.code = 302
        redirect.headers = Message()
        redirect.headers["Location"] = download_url
        lines = ["##[error]first problem", "main.c:3: fatal error: missing header"]
        lines += [f"AssertionError: case {i}" for i in range(40)]
        log = BytesIO(("step started\n\x1b[31m" + lines[0] + "\x1b[0m\n" + "\n".join(lines[1:])).encode())
        log.code = 200
        log.headers = Message()
        self.opener.open.side_effect = [redirect, log]
        path = f"/api/job-errors?repo={REPO}&number=85"

        status, sample = self.request(path)

        self.assertEqual(status, 200)
        self.assertEqual(sample, {"data": lines[:40], "last_good_at": 100, "age_seconds": 0,
                                  "stale": False, "error": None})
        self.now += 30
        self.assertEqual(self.request(path), (200, sample | {"age_seconds": 30, "stale": True}))
        self.assertEqual(self.poller.status()["rest"]["counted_last_hour"], 1)
        api, signed = [call.args[0] for call in self.opener.open.call_args_list]
        self.assertEqual(api.full_url, f"https://api.github.com{ROOT}/actions/jobs/85/logs")
        self.assertEqual(signed.full_url, download_url)
        self.assertIsNone(signed.get_header("Authorization"))
