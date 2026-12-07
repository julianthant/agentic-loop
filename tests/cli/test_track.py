import io
import json
import os
import unittest
from contextlib import redirect_stderr
from email.message import Message
from unittest.mock import patch
from urllib.error import HTTPError

from fleet.cli import main

SESSION = {"FLEET_REPO": "team/project", "FLEET_ISSUE": "13", "FLEET_ROLE": "coder",
           "FLEET_DISPATCH_ID": "ctx_one", "ORCA_TERMINAL_HANDLE": "pane-one",
           "FLEET_API_URL": "http://tracking.test"}


class FakeTracking:
    """Answers tracking API requests in place of urlopen and records them."""

    def __init__(self, refuse=None):
        self.requests = []
        self.refuse = refuse

    def __call__(self, request, timeout):
        body = json.loads(request.data) if request.data else None
        self.requests.append((request.get_method(), request.full_url, body))
        route = request.full_url.split("/api/")[1].split("?")[0]
        if route == self.refuse:
            raise HTTPError(request.full_url, 409, "Conflict", Message(),
                            io.BytesIO(b'{"error": "Current session does not own the lease"}'))
        return io.BytesIO(json.dumps({"ok": route}).encode())


class TrackCommandTest(unittest.TestCase):
    def invoke(self, tracking, *args, state="CI running", **env):
        err = io.StringIO()
        with (patch.dict(os.environ, SESSION | env, clear=True), patch("fleet.cli.track.urlopen", tracking),
              redirect_stderr(err)):
            code = main(["track", "--state", state, "--step", "Waiting for CI on abc1234", *args])
        return code, err.getvalue()

    def test_writes_lease_stage_then_card_stage_and_step(self):
        tracking = FakeTracking()
        self.assertEqual(self.invoke(tracking), (0, ""))
        where = "http://tracking.test/api/{}?repo=team%2Fproject&number=13"
        self.assertEqual(tracking.requests, [
            ("POST", where.format("leases"), {"action": "stage", "role": "coder", "stage": "CI running",
                                              "dispatch": "ctx_one", "terminal": "pane-one"}),
            ("POST", where.format("cards"), {"field": "stage", "value": "CI running",
                                             "owner": {"role": "coder", "dispatch": "ctx_one", "terminal": "pane-one"}}),
            ("POST", where.format("cards"), {"field": "step", "value": "Waiting for CI on abc1234",
                                             "owner": {"role": "coder", "dispatch": "ctx_one", "terminal": "pane-one"}}),
        ])

    def test_flags_override_the_session_environment(self):
        tracking = FakeTracking()
        self.assertEqual(self.invoke(tracking, "--repo", "team/other", "--issue", "7", "--role", "reviewer")[0], 0)
        self.assertTrue(all("repo=team%2Fother&number=7" in url for _, url, _ in tracking.requests))
        self.assertEqual(tracking.requests[0][2]["role"], "reviewer")

    def test_coders_and_reviewers_cannot_track_the_hold_state(self):
        for role in ("coder", "reviewer"):
            for state in ("Needs you", "nEeDs YoU"):
                with self.subTest(role=role, state=state):
                    tracking = FakeTracking()
                    code, err = self.invoke(tracking, state=state, FLEET_ROLE=role)
                    self.assertEqual(code, 1)
                    self.assertEqual(tracking.requests, [])
                    self.assertIn("keep your current stage", err)
                    self.assertIn("fleet ask", err)
                    self.assertEqual(len(err.splitlines()), 1)

    def test_a_session_that_does_not_own_the_lease_leaves_the_card_alone(self):
        tracking = FakeTracking(refuse="leases")
        code, err = self.invoke(tracking)
        self.assertEqual(code, 1)
        self.assertIn("HTTP 409: Current session does not own the lease", err)
        self.assertEqual(len(tracking.requests), 1)

    def test_needs_the_session_identity(self):
        tracking = FakeTracking()
        code, err = self.invoke(tracking, FLEET_DISPATCH_ID="")
        self.assertEqual((code, tracking.requests), (1, []))
        self.assertIn("FLEET_DISPATCH_ID", err)

    def test_an_empty_step_is_refused_before_any_write(self):
        tracking = FakeTracking()
        with self.assertRaises(SystemExit):
            with patch.dict(os.environ, SESSION, clear=True), patch("fleet.cli.track.urlopen", tracking), \
                    redirect_stderr(io.StringIO()):
                main(["track", "--state", "Coding", "--step", " "])
        self.assertEqual(tracking.requests, [])

    def test_unreachable_tracking_fails_fast(self):
        def unreachable(request, timeout):
            self.assertLessEqual(timeout, 10)
            raise OSError("connection refused")
        code, err = self.invoke(unreachable)
        self.assertEqual(code, 1)
        self.assertIn("tracking API unavailable", err)
