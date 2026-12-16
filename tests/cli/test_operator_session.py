from hashlib import sha256
from unittest.mock import patch

from fleet.store import open_project
from tests.cli.controls_support import REPO, ControlsCase

REDIRECT = ("redirect-wait", "7", "--expected", "Waiting on: operator to choose a window", "--dependency", "8")
PROTECTED = (
    REDIRECT,
    ("force-land", "7", "--reason", "Provider offline"),
    ("batch", "add-pr", "16", "--repo", REPO, "--branch", "task/a", "--head", "a" * 40, "--scope", "docs/"),
    ("landing", "drain"),
    ("landing", "switch", "serial"),
)


class OperatorSessionTest(ControlsCase):
    def setUp(self):
        self.enterContext(patch.dict("os.environ", {}, clear=True))
        super().setUp()
        self.enterContext(patch.dict("os.environ", {"HOME": str(self.root.parent), "FLEET_OPERATOR_TOKEN": "shell-secret"}))
        with open_project(self.database) as store:
            store.set_operator_digest(sha256(b"shell-secret").hexdigest())

    def test_protected_commands_stop_before_execution_or_relay(self):
        launch = {"ORCA_AGENT_LAUNCH_TOKEN": "launch-secret"}
        sessions = (
            (launch, "outside Orca"),
            (launch | {"FLEET_ROLE": "coder", "FLEET_ISSUE": "7", "FLEET_DISPATCH_ID": "id"}, "worker"),
            ({"FLEET_ROLE": "reviewer"}, "worker"),
            ({"FLEET_ROLE": "advisor"}, "advisor"),
            ({"FLEET_ISSUE": "7"}, "worker"),
            ({"FLEET_DISPATCH_ID": "id"}, "worker"),
            (launch | {"FLEET_ROLE": "operator", "FLEET_DISPATCH_ID": "id"}, "worker"),
        )
        with patch("fleet.cli.start.relay") as relay, patch("fleet.cli.start.controls") as controls:
            for command in PROTECTED:
                for env, reason in sessions:
                    with self.subTest(command=command, keys=list(env)), patch.dict("os.environ", env):
                        code, out, err = self.fleet(*command)
                        self.assertEqual((code, out), (1, ""))
                        self.assertIn(reason, err)
                        self.assertNotIn("secret", err)
                        if env == launch:
                            self.assertIn("private operator shell", err)
                            self.assertNotIn("worker", err)
            relay.assert_not_called()
            controls.assert_not_called()

    def test_orca_still_allows_status_and_relays_ordinary_controls(self):
        with (patch.dict("os.environ", {"ORCA_AGENT_LAUNCH_TOKEN": "launch-secret"}),
              patch("fleet.cli.start.relay", return_value=0) as relay):
            self.assertEqual(self.fleet("landing", "status")[0], 0)
            relay.assert_not_called()
            self.assertEqual(self.fleet("restart", "7")[0], 0)
            relay.assert_called_once()

    def test_redirect_reports_service_and_private_shell_authentication_separately(self):
        for env, reason in (
            ({"FLEET_OPERATOR_TOKEN": ""}, "operator token is missing"),
            ({"FLEET_OPERATOR_TOKEN": "wrong-secret"}, "operator token is invalid"),
            ({"FLEET_API_TOKEN": "shell-secret"}, "separate operator token"),
            ({"FLEET_API_TOKEN": "api-secret"}, "matching operator wait"),
        ):
            with self.subTest(reason=reason), patch.dict("os.environ", env):
                code, out, err = self.fleet(*REDIRECT)
                self.assertEqual((code, out), (1, ""))
                self.assertIn(reason, err)
                self.assertNotIn("secret", err)

        with open_project(self.database) as store:
            store.set_operator_digest("")
        with patch.dict("os.environ", {"FLEET_OPERATOR_TOKEN_SHA256": sha256(b"shell-secret").hexdigest()}):
            code, out, err = self.fleet(*REDIRECT)
            self.assertEqual((code, out), (1, ""))
            self.assertIn("tracking service", err)
            self.assertIn("not configured", err)
            self.assertNotIn("secret", err)
            self.assertNotIn(sha256(b"shell-secret").hexdigest(), err)
