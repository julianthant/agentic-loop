import json
import unittest
from io import BytesIO
from unittest.mock import patch
from urllib.error import HTTPError

from fleet.github.client import GitHub, GitHubError
from fleet.loop.run.inputs import TrackingClient, TrackingError
from tests.github.fake import FakeGh


class BoardWritesTest(unittest.TestCase):
    def test_migration_confirms_held_before_removing_later_and_preserves_unrelated_labels(self):
        calls = []

        def run(args, payload):
            method, path = args[2:4]
            calls.append((method, path))
            if path.endswith("/issues/1"):
                return FakeGh.reply(0, {"labels": [{"name": "later"}, {"name": "keep"}]})
            if method == "GET":
                return FakeGh.reply(0, {"name": "held"})
            if method == "POST":
                self.assertEqual(json.loads(payload), {"labels": ["held"]})
                return FakeGh.reply(0, [{"name": "held"}] if confirm else [])
            return FakeGh.reply(0, [{"name": "held"}])

        with patch("fleet.loop.run.inputs.GitHub", return_value=GitHub(run)):
            client = TrackingClient("http://tracking.example")
            confirm = False
            with self.assertRaises(GitHubError):
                client.write_labels("org/app", 1, {"held"}, {"later"})
            self.assertEqual(calls[-1], ("POST", "repos/org/app/issues/1/labels"))
            confirm = True
            client.write_labels("org/app", 1, {"held"}, {"later"})
            self.assertEqual(calls[-1], ("DELETE", "repos/org/app/issues/1/labels/later"))

    def test_status_refusal_reaches_the_caller(self):
        def refuse(request, timeout):
            raise HTTPError(request.full_url, 400, "Bad Request", {}, BytesIO(b'{"error":"Unknown option Held"}'))

        with self.assertRaisesRegex(TrackingError, "Unknown option Held"):
            TrackingClient("http://tracking.example", opener=refuse).write_card("org/app", 1, "status", "Held")

    def test_migration_does_not_recreate_a_hold_the_operator_removed(self):
        def run(args, payload):
            self.assertEqual(args[2:4], ["GET", "repos/org/app/issues/1"])
            return FakeGh.reply(0, {"labels": []})

        with patch("fleet.loop.run.inputs.GitHub", return_value=GitHub(run)):
            with self.assertRaisesRegex(GitHubError, "hold changed"):
                TrackingClient("http://tracking.example").write_labels("org/app", 1, {"held"}, {"later"})
