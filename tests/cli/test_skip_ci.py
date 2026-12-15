import io
import json
import os
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from fleet.cli import main
from tests.config import write_workflows
from tests.tracking.api.test_custody import EXAMPLE

REPLY = {"issue": 7, "sha": "a" * 40, "posted": True, "comment": "https://github.test/c/skip"}


class SkipCICommandTest(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        write_workflows(self.root, "release.yml")
        (self.root / "fleet.toml").write_text(EXAMPLE)
        self.call = self.enterContext(patch("fleet.cli.skip_ci.call", return_value=REPLY))

    def fleet(self, environment):
        out, error = io.StringIO(), io.StringIO()
        with (patch.dict(os.environ, {"FLEET_API_URL": "http://127.0.0.1:8790", **environment}, clear=True),
              redirect_stdout(out), redirect_stderr(error)):
            code = main(["skip-ci", "7", "--reason", "runner outage", "--project", str(self.root)])
        return code, out.getvalue(), error.getvalue()

    def test_the_operator_token_goes_to_the_ci_skips_route_with_the_issue_and_reason(self):
        code, out, _ = self.fleet({"FLEET_API_TOKEN": "shared", "FLEET_OPERATOR_TOKEN": "private"})
        self.assertEqual((code, json.loads(out)), (0, REPLY))
        [call] = self.call.call_args_list
        request = call.args[1]
        target = urlsplit(request.full_url)
        self.assertEqual(target.path, "/api/ci-skips")
        self.assertEqual(parse_qs(target.query)["number"], ["7"])
        self.assertEqual(request.unredirected_hdrs["X-fleet-operator-token"], "private")
        self.assertEqual(json.loads(request.data), {"reason": "runner outage"})

    def test_a_worker_or_reviewer_lease_is_refused_before_any_request(self):
        for role in ("coder", "reviewer"):
            code, _, error = self.fleet({"FLEET_ROLE": role, "FLEET_OPERATOR_TOKEN": "private"})
            self.assertEqual(code, 1)
            self.assertIn("for the operator", error)
        self.call.assert_not_called()

    def test_a_shell_without_the_operator_token_is_refused(self):
        code, _, error = self.fleet({"FLEET_API_TOKEN": "shared"})
        self.assertEqual(code, 1)
        self.assertIn("FLEET_OPERATOR_TOKEN", error)
        self.call.assert_not_called()
