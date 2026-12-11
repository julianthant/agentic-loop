import json
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from fleet.loop.run.inputs import TIMEOUT, TrackingClient, TrackingError

REPO = "acme/loop"
ISSUES = "http://tracking.example/api/issues?repo=acme%2Floop"
FRESH_ROWS = [{"number": 42, "title": "visible again"}]
OTHER_ROWS = [{"number": 9, "title": "rows"}]
READY_ROWS = [{"number": 3, "title": "already fresh"}]


class Script:
    def __init__(self, samples):
        self.samples = list(samples)
        self.calls = []

    def __call__(self, request, timeout):
        self.calls.append((request.full_url, timeout))
        sample = self.samples.pop(0)
        if isinstance(sample, Exception):
            raise sample
        return _Body(json.dumps(sample).encode())


class _Body:
    def __init__(self, raw):
        self.raw = raw

    def read(self):
        return self.raw

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


def envelope(data, *, stale=False, error=None):
    return {"data": data, "stale": stale, "error": error}


class SampleRetryTest(unittest.TestCase):
    def assert_reads(self, script, count):
        self.assertEqual(script.calls, [(ISSUES, TIMEOUT)] * count)

    def test_transient_reads_back_off_then_return_the_fresh_sample(self):
        for failure in (HTTPError(ISSUES, 503, "unavailable", {}, None),
                        TimeoutError("read timed out"), URLError(TimeoutError("connect timed out"))):
            with self.subTest(failure=failure):
                script = Script([failure, envelope(FRESH_ROWS)])
                client = TrackingClient("http://tracking.example", opener=script)
                with patch("fleet.loop.run.inputs.sleep") as wait:
                    self.assertEqual(client.issues(REPO), FRESH_ROWS)
                self.assert_reads(script, 2)
                wait.assert_called_once_with(1)

    def test_persistent_transport_error_reports_the_last_failure(self):
        script = Script([TimeoutError("first timeout"), HTTPError(ISSUES, 502, "last failure", {}, None)])
        client = TrackingClient("http://tracking.example", opener=script)
        with patch("fleet.loop.run.inputs.sleep") as wait:
            with self.assertRaisesRegex(TrackingError, "tracking GET issues: HTTP Error 502: last failure"):
                client.issues(REPO)
        self.assert_reads(script, 2)
        wait.assert_called_once_with(1)

    def test_non_transient_reads_do_not_retry(self):
        for failure in (HTTPError(ISSUES, 429, "rate limited", {}, None), ValueError("invalid JSON")):
            with self.subTest(failure=failure):
                script = Script([failure])
                client = TrackingClient("http://tracking.example", opener=script)
                with patch("fleet.loop.run.inputs.sleep") as wait:
                    with self.assertRaises(TrackingError):
                        client.issues(REPO)
                self.assert_reads(script, 1)
                wait.assert_not_called()

    def test_card_assignment_retries_but_operator_hold_does_not(self):
        reply = {"stage": {"name": "Coding"}}
        script = Script([TimeoutError("lost card reply"), reply, TimeoutError("lost hold reply")])
        client = TrackingClient("http://tracking.example", opener=script)
        with patch("fleet.loop.run.inputs.sleep") as wait:
            self.assertEqual(client.write_card(REPO, 42, "stage", "Coding"), reply)
            with self.assertRaisesRegex(TrackingError, "lost hold reply"):
                client.write_card(REPO, 42, "stage", "needs you")
        self.assertEqual(len(script.calls), 3)
        wait.assert_called_once_with(1)

    def test_a_stale_sample_then_a_fresh_list_returns_that_list(self):
        script = Script([
            envelope([{"number": 1, "title": "old"}], stale=True, error="first sample only"),
            envelope(FRESH_ROWS, stale=False, error=None),
        ])
        client = TrackingClient("http://tracking.example", opener=script)
        self.assertEqual(client.issues(REPO), FRESH_ROWS)
        self.assert_reads(script, 2)

    def test_a_non_list_sample_then_a_fresh_list_returns_that_list(self):
        script = Script([
            envelope({"number": 9}, stale=False, error=None),
            envelope(OTHER_ROWS, stale=False, error=None),
        ])
        client = TrackingClient("http://tracking.example", opener=script)
        self.assertEqual(client.issues(REPO), OTHER_ROWS)
        self.assert_reads(script, 2)

    def test_a_fresh_list_performs_one_read(self):
        script = Script([envelope(READY_ROWS, stale=False, error=None)])
        client = TrackingClient("http://tracking.example", opener=script)
        self.assertEqual(client.issues(REPO), READY_ROWS)
        self.assert_reads(script, 1)

    def test_two_stale_samples_refuse_with_the_second_stale_and_error(self):
        script = Script([
            envelope([], stale="first-sample-was-stale", error="first sample only"),
            envelope([], stale="second-sample-was-stale", error="cursor lagged behind the board"),
        ])
        client = TrackingClient("http://tracking.example", opener=script)
        with self.assertRaises(TrackingError) as caught:
            client.issues(REPO)
        message = str(caught.exception)
        self.assertIn("tracking has no fresh issues for acme/loop", message)
        self.assertIn("second-sample-was-stale", message)
        self.assertIn("cursor lagged behind the board", message)
        self.assertNotIn("first-sample-was-stale", message)
        self.assertNotIn("first sample only", message)
        self.assert_reads(script, 2)

    def test_a_second_non_list_sample_refuses(self):
        script = Script([
            envelope({"rows": []}, stale=False, error="first shape"),
            envelope("still-not-a-list", stale=False, error="second sample was not a list"),
        ])
        client = TrackingClient("http://tracking.example", opener=script)
        with self.assertRaises(TrackingError) as caught:
            client.issues(REPO)
        message = str(caught.exception)
        self.assertIn("tracking has no fresh issues for acme/loop", message)
        self.assertIn("second sample was not a list", message)
        self.assertNotIn("first shape", message)
        self.assert_reads(script, 2)
