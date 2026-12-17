import json
import os
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from fleet.config import load_machine
from fleet.store import LeaseSession, open_project
from fleet.tracking.api import Project, Tracking, make_server
from fleet.tracking.api.worker_settings import local_settings
from tests.tracking.api.fakes import FakePoller

REPO = "team/project"
CONFIG = """
[accounts]
local_host = "mac"
[accounts.first]
agent = "codex"
hosts = ["mac"]
orca_id = "secret-identity"
[accounts.second]
agent = "claude"
hosts = ["mac"]
[limits.first]
sessions = 3
stop = { weekly = 95 }
[limits.second]
sessions = { opus = 1, sonnet = 2 }
[loop]
paused = true
"""


class WorkerSettingsTest(TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {"FLEET_CONFIG_DIR": str(root)}))
        self.config = root / "config.toml"
        self.config.write_text(CONFIG)
        tracking = Tracking({REPO: Project(root / "project.sqlite3")}, FakePoller(), accounts_database=root / "accounts.sqlite3")
        self.serve(tracking, token="shared", operator_digest=sha256(b"private").hexdigest())

    def serve(self, tracking, **options):
        server = self.enterContext(make_server(("127.0.0.1", 0), tracking, **options))
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.url = f"http://127.0.0.1:{server.server_port}/api/worker-settings"

    def request(self, body=None, token="private", status=200, *, headers=None):
        headers = {"Authorization": "Bearer shared"} if headers is None else dict(headers)
        if body is not None:
            headers["Content-Type"] = "application/json"
            if token is not None:
                headers["X-Fleet-Operator-Token"] = token
        try:
            response = urlopen(Request(self.url, None if body is None else json.dumps(body).encode(), headers), timeout=5)
        except HTTPError as error:
            response = error
        with response:
            result = json.load(response)
            self.assertEqual(response.status, status, result)
            return result

    def edit(self):
        view = self.request()
        self.assertNotIn("secret-identity", json.dumps(view))
        self.assertTrue(view["writable"])
        return {key: view[key] for key in ("revision", "accounts", "projects", "handoffs", "project_handoffs")}

    def test_plan_membership_affects_revision_without_exposing_provider_ids(self):
        before = self.edit()
        self.config.write_text(CONFIG.replace('agent = "codex"', 'agent = "codex"\nplan = " Plus "'))
        view = self.request()
        self.assertEqual(view["plans"], {"first": "Plus"})
        self.assertNotIn("secret-identity", json.dumps(view))
        self.assertNotEqual(before["revision"], view["revision"])
        self.request(before, status=409)
        self.config.write_text(CONFIG.replace('agent = "codex"', 'agent = "codex"\nplan = 2'))
        self.request(status=503)

    def test_local_settings_need_no_credentials_and_group_accounts_by_agent(self):
        root = self.config.parent
        self.config.write_text(CONFIG + '\n[accounts.third]\nagent = "codex"\nhosts = ["mac"]\n')
        tracking = Tracking({REPO: Project(root / "local.sqlite3")}, FakePoller(), accounts_database=root / "local-accounts.sqlite3")
        self.serve(tracking, host_names=("remote.example",))
        view = self.request(headers={})
        self.assertEqual(view["agents"], {"codex": ["first", "third"], "claude": ["second"]})
        self.assertTrue(view["writable"])
        self.assertFalse(view["operator_required"])
        body = self.edit()
        body["projects"][REPO] = 2
        self.request(body, None, 403, headers={"Forwarded": "for=192.0.2.1"})
        self.request(body, None, 403, headers={"X-Forwarded-For": "192.0.2.1"})
        denied = self.request(body, None, 403, headers={"Origin": "https://foreign.example"})
        self.assertEqual(denied["error"], "Origin must match the service")
        remote = {"Host": self.url.split("/")[2].replace("127.0.0.1", "remote.example")}
        self.assertFalse(self.request(headers=remote)["writable"])
        self.request(body, None, 403, headers=remote)
        saved = self.request(body, None, headers={})
        self.assertEqual(saved["projects"][REPO], 2)
        self.assertTrue(load_machine()["paused"])

    def test_local_settings_keep_service_auth_when_the_page_supplies_an_api_token(self):
        root = self.config.parent
        tracking = Tracking({REPO: Project(root / "token.sqlite3")}, FakePoller(), accounts_database=root / "token-accounts.sqlite3")
        self.serve(tracking, token="shared")
        self.request(status=401, headers={})
        body = self.edit()
        body["projects"][REPO] = 1
        self.request(body, None, 401, headers={})
        saved = self.request(body, None)
        self.assertEqual(saved["projects"][REPO], 1)
        self.assertFalse(saved["operator_required"])

    def test_remote_peer_cannot_gain_local_access_with_a_loopback_host_header(self):
        for host in ("localhost:8790", "127.0.0.1:8790"):
            handler = SimpleNamespace(client_address=("192.0.2.1", 1234), headers={"Host": host})
            self.assertFalse(local_settings(handler))

    def test_apply_restore_and_follow_unedited_defaults(self):
        body = self.edit()
        body["accounts"]["first"]["enabled"] = False
        body["accounts"]["second"]["sessions"]["opus"] = 4
        body["projects"][REPO] = 0
        saved = self.request(body)
        self.assertEqual(self.request(), saved)
        self.assertEqual(self.config.read_text(), CONFIG)
        machine = load_machine()
        self.assertTrue(machine["paused"])
        self.assertEqual(machine["limits"]["first"], {"sessions": 0, "stop": {"weekly": 95}})
        self.assertEqual(machine["limits"]["second"]["sessions"], {"opus": 4, "sonnet": 2})
        self.assertEqual(machine["project_limits"], {REPO: 0})
        self.config.write_text(CONFIG.replace("sessions = 3", "sessions = 5"))
        self.request(self.edit() | {"revision": saved["revision"]}, status=409)
        changed = self.edit()
        self.assertEqual(changed["accounts"]["first"]["sessions"], 5)
        changed["accounts"]["first"]["enabled"] = True
        changed["accounts"]["second"]["sessions"]["opus"] = 1
        changed["projects"][REPO] = None
        self.request(changed)
        self.assertEqual(load_machine()["limits"]["first"]["sessions"], 5)
        self.assertEqual(load_machine()["project_limits"], {})

    def test_project_selection_counts_tickets_once_and_offsets_the_account_reduction(self):
        with open_project(self.config.parent / "project.sqlite3") as store:
            for issue in range(1, 6):
                store.open_lease(issue, "coder", repository=REPO, stage="Coding", session=LeaseSession(
                    f"ctx_{issue}", f"term_{issue}", "mac", "first", "codex/gpt/medium", "normal"))
        view = self.request()
        self.assertEqual(view["active"], {REPO: 5})
        ids = [worker["id"] for worker in view["workers"]]
        body = self.edit()
        body["accounts"]["first"]["sessions"] = 2
        body["projects"][REPO] = 2
        for choices in ([], ids[:2], ids[:4], [ids[0]] * 3, ids[:2] + ["unknown"]):
            self.request(body | {"project_handoffs": choices}, status=400)
        self.request(body | {"project_handoffs": ids[::2], "handoffs": [ids[0]]}, status=400)
        saved = self.request(body | {"project_handoffs": ids[::2]})
        self.assertCountEqual(saved["project_handoffs"], ids[::2])
        self.assertEqual(saved["handoffs"], [])

    def test_require_exact_handoffs_and_reject_a_changed_worker_list(self):
        with open_project(self.config.parent / "project.sqlite3") as store:
            for issue in range(1, 6):
                session = LeaseSession(f"ctx_{issue}", f"term_{issue}", "mac", "first", "codex/gpt/medium", "normal")
                store.open_lease(issue, "coder", repository=REPO, stage="Coding", session=session)
        view = self.request()
        ids = [row["id"] for row in view["workers"]]
        self.assertEqual(len(ids), 5)
        self.assertNotIn("term_1", json.dumps(view))
        body = self.edit()
        body["accounts"]["first"]["sessions"] = 2
        for choices in ([], ids[:2], ids[:4], [ids[0]] * 3, ids[:2] + ["unknown"]):
            self.request(body | {"handoffs": choices}, status=400)
        saved = self.request(body | {"handoffs": ids[::2]})
        self.assertCountEqual(saved["handoffs"], ids[::2])
        with open_project(self.config.parent / "project.sqlite3") as store:
            with store._connection:
                store._connection.execute("UPDATE leases SET dispatch = 'replacement' WHERE issue = 1")
        self.request(body | {"revision": saved["revision"], "handoffs": ids[::2]}, status=409)
        self.assertEqual(self.request()["handoffs"], [])

    def test_family_caps_follow_baseline_changes_without_changing_other_models(self):
        body = self.edit()
        body["accounts"]["second"]["sessions"]["opus"] = 0
        self.request(body)
        self.config.write_text(CONFIG.replace("sonnet = 2", "sonnet = 4"))
        self.assertEqual(load_machine()["limits"]["second"]["sessions"], {"opus": 0, "sonnet": 4})
        for invalid in (3, {"opus": 1}, {"opus": 1, "sonnet": 2, "new": 4}, {"opus": False, "sonnet": 1}):
            body = self.edit()
            body["accounts"]["second"]["sessions"] = invalid
            self.request(body, status=400)
        self.assertEqual(self.edit()["accounts"]["second"]["sessions"], {"opus": 0, "sonnet": 4})

    def test_require_operator_and_validate_all_values_before_replacing(self):
        body = self.edit()
        self.assertTrue(self.request()["operator_required"])
        for token in (None, "", "shared", "wrong"):
            self.request(body, token, 403)
        for projects in ({REPO: -1}, {REPO: True}, {REPO: 1.5}, {"unknown": 2}, {}):
            self.request(body | {"projects": projects}, status=400)
        for account in ({"enabled": 1, "sessions": 2}, {"enabled": False, "sessions": {"opus": 1}},
                        {"enabled": True, "sessions": False}, {"enabled": True, "sessions": 1, "hosts": []}):
            self.request(body | {"accounts": body["accounts"] | {"first": account}}, status=400)
        self.assertEqual(self.edit(), body)
        self.request(body | {"projects": {REPO: 2}})
        self.request(body, status=409)
        self.assertEqual(load_machine()["project_limits"], {REPO: 2})
