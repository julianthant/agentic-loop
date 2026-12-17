import json

from fleet.accounts.worker_limits import worker_id
from fleet.config import load_machine
from fleet.store import seats
from fleet.store.accounts import AccountKey

from .support import LoopCase, REPO, ROUTE, row


class WorkerSettingsTest(LoopCase):
    def setUp(self):
        super().setUp()
        (self.dir / "config.toml").write_text(
            'orca_route = ["codex"]\n[accounts]\nlocal_host = "mac"\n[accounts.acct-mac]\nagent = "codex"\nhosts = ["mac"]\n'
            '[tiers]\nnormal = ["codex/gpt-sol/medium"]\n')
        self.loop.read_machine = lambda: load_machine({"FLEET_CONFIG_DIR": str(self.dir)})

    def settings(self, tickets, sessions=5, handoffs=(), project_handoffs=()):
        (self.dir / "worker-settings.json").write_text(json.dumps({
            "accounts": {"acct-mac": {"sessions": sessions}}, "projects": {REPO: tickets}, "handoffs": handoffs,
            "project_handoffs": project_handoffs,
        }))

    def test_tick_counts_pending_starts_and_reloads_limits(self):
        self.tracking.rows = [row(), row(2, body="Tier: normal\nKind: backend\nBranch: task/b")]
        self.settings(0)
        starts = [action for action in self.check()["actions"] if action["kind"] == "start"]
        self.assertEqual([action["state"] for action in starts], ["waiting: project ticket limit"] * 2)
        self.assertEqual(self.orcas["mac"].workers, [])
        self.settings(1)
        self.check()
        self.assertEqual(len(self.leases()), 1)
        self.settings(0)
        self.check()
        self.assertEqual(len(self.leases()), 1)
        self.settings(2)
        self.check()
        self.assertEqual(len(self.leases()), 2)

    def test_operator_chooses_three_of_five_and_only_those_workers_are_prompted(self):
        self.tracking.rows = [row(i, status="In Progress") for i in range(1, 6)]
        for i in range(1, 6):
            self.open_lease(issue=i, age=i * 30)
        chosen = {1, 3, 5}
        keys = [worker_id(lease) for lease in self.leases() if lease.issue in chosen]
        self.settings(5, 2, keys[:2])
        result = self.check()
        self.assertEqual(result["handoffs_needed"], 3)
        self.assertFalse(any(action["kind"] == "move" for action in result["actions"]))
        self.settings(5, 2, keys)
        result = self.check()
        self.assertEqual({a["issue"] for a in result["actions"] if a["kind"] == "move"}, chosen)
        prompts = [fields for name, fields in self.orcas["mac"].calls if name == "send_text" and "fleet handoff" in fields["text"]]
        self.assertEqual({fields["terminal"] for fields in prompts}, {f"term_old_{i}" for i in chosen})
        self.assertEqual(len(self.leases()), 5)

    def test_only_the_selected_three_of_five_receive_the_project_handoff(self):
        self.tracking.rows = [row(i, status="In Progress") for i in range(1, 6)]
        for issue in range(1, 6):
            self.open_lease(issue=issue, age=10)
        choices = [worker_id(lease) for lease in self.leases() if lease.issue in {2, 3, 5}]
        self.settings(2, project_handoffs=choices[:2])
        self.assertEqual(self.check()["handoffs_needed"], 3)
        self.settings(2, project_handoffs=choices)
        self.check()
        self.check()
        sent = [data["terminal"] for name, data in self.orcas["mac"].calls
                if name == "send_text" and "fleet done --project-handoff" in data["text"]]
        self.assertCountEqual(sent, ["term_old_2", "term_old_3", "term_old_5"])
        self.assertEqual(len(self.leases()), 5)

    def test_disabled_account_and_unreadable_override_do_not_start_workers(self):
        path = self.dir / "worker-settings.json"
        path.write_text(json.dumps({"accounts": {"acct-mac": {"enabled": False}}, "projects": {}, "handoffs": []}))
        self.check()
        self.assertEqual(self.leases(), [])
        path.write_text("{")
        broken = self.check()
        self.assertIn("config_error", broken)
        self.assertTrue(broken["paused"])
        self.assertEqual(self.leases(), [])
        self.settings(2)
        self.check()
        self.assertEqual([lease.issue for lease in self.leases()], [1])

    def test_paused_tick_never_requests_a_handoff(self):
        self.open_lease(age=30)
        self.tracking.rows = [row(1, status="In Progress")]
        self.settings(0, 0, [worker_id(self.leases()[0])])
        with (self.dir / "config.toml").open("a") as file:
            file.write("[loop]\npaused = true\n")
        self.assertTrue(self.check()["paused"])
        self.assertFalse(any(name == "send_text" for name, _ in self.orcas["mac"].calls))

    def test_reservation_counts_distinct_issues_in_the_same_project(self):
        def reserve(number, role):
            return self.accounts.reservations(
                seats.admit, f"start-{number}-{role}", AccountKey("mac", "codex", "acct-mac"), ROUTE, object(),
                now=self.clock.now, occupancy=lambda *_: ([], set()), decide=lambda *_: None,
                slot=(str(self.project.database.resolve()), number, role), ticket_limit=1)
        self.assertIsNone(reserve(1, "coder"))
        self.assertIsNone(reserve(1, "reviewer"))
        self.assertEqual(reserve(2, "coder"), "project ticket limit")
