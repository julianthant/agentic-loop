import tempfile
import unittest
from pathlib import Path

from fleet.config import ConfigError, load_machine
from fleet.config.machine import DEFAULT_ROLES, DEFAULT_SESSIONS, DEFAULT_TIERS

EXAMPLE = (Path(__file__).resolve().parents[2] / "docs" / "config" / "config.toml").read_text()


class MachineConfigTest(unittest.TestCase):
    def load(self, text=None):
        with tempfile.TemporaryDirectory() as folder:
            if text is not None:
                (Path(folder) / "config.toml").write_text(text)
            return load_machine({"FLEET_CONFIG_DIR": folder})

    def test_defaults_match_the_spec_tier_table(self):
        config = self.load()
        self.assertEqual(list(config["tiers"]), ["normal", "hard", "top"])
        self.assertEqual(config["tiers"]["normal"], [
            "codex/gpt-6.2-sol/medium",
            "claude/claude-sonnet-5-5/medium",
            "antigravity/gemini-4-neon-high/-",
        ])
        self.assertEqual(config["tiers"]["hard"], [
            "codex/gpt-6.2-sol/xhigh",
            "claude/claude-opus-5-5/medium",
            "antigravity/gemini-4-neon-xhigh/-",
        ])
        self.assertEqual(config["tiers"]["top"], ["claude/claude-fable-5-2/medium", "codex/gpt-6.2-astra/medium"])
        self.assertEqual(config["roles"]["planner"], "claude/claude-fable-5-2/medium")
        self.assertEqual(config["roles"]["orchestrator"], "claude/claude-opus-5-5/medium")
        self.assertEqual(config["roles"]["audit_lead"], "claude/claude-opus-5-5/medium")
        self.assertEqual(len(config["roles"]["audit_workers"]), 3)
        self.assertEqual(config["accounts"], {})
        self.assertEqual(config["limits"], {})

    def test_split_weights_default_and_charge_unleased_sessions_to_their_agent(self):
        weights = {"hard": 2, "top": 2, "normal": 1, "reviewer": 1, "advisor": 1, "orchestrator": 2, "planner": 2}
        self.assertEqual(self.load()["split"], weights | {"base": {"claude": 2}})
        configured = self.load('[split]\nhard = 3\nplanner = 1\nunleased = ["orchestrator", "planner"]\n')["split"]
        self.assertEqual(configured, weights | {"hard": 3, "planner": 1, "base": {"claude": 3}})
        self.assertEqual(self.load("[split]\nunleased = []\n")["split"]["base"], {})
        for invalid in ("hard = -1", "normal = true", "claude = 2", 'unleased = ["reviewer"]'):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ConfigError, "split"):
                self.load(f"[split]\n{invalid}\n")

    def test_a_listed_orchestrator_or_planner_route_is_a_config_error(self):
        for name, table in (("orchestrator", ""), ("planner", '[split]\nunleased = ["planner"]\n')):
            with self.subTest(name=name), self.assertRaisesRegex(ConfigError, f"roles.{name}"):
                self.load(f'[roles]\n{name} = ["claude/opus/medium"]\n{table}')

    def test_a_fill_target_must_be_a_date(self):
        for value in ('"2026-12-10"', "2026-12-10"):
            self.assertIn("fill_weekly_by", self.load(f"[limits.a]\nfill_weekly_by = {value}\n")["limits"]["a"])
        with self.assertRaisesRegex(ConfigError, "fill_weekly_by"):
            self.load('[limits.a]\nfill_weekly_by = "soon"\n')

    def test_park_windows_default_and_can_be_overridden_per_agent(self):
        self.assertEqual(self.load()["park_minutes"], {"claude": 55, "codex": 1380})
        self.assertEqual(self.load("[loop.park_minutes]\nclaude = 0\n")["park_minutes"],
                         {"claude": 0, "codex": 1380})
        for invalid in ("claude = -1", "codex = true", "unknown = 5"):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ConfigError, "loop.park_minutes"):
                self.load(f"[loop.park_minutes]\n{invalid}\n")

    def test_gate_hold_defaults_and_rejects_invalid_minutes(self):
        self.assertEqual(self.load()["gate_hold_minutes"], 120)
        self.assertEqual(self.load("[loop]\ngate_hold_minutes = 5\n")["gate_hold_minutes"], 5)
        for invalid in ("-1", "true", '"soon"'):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ConfigError, "loop.gate_hold_minutes"):
                self.load(f"[loop]\ngate_hold_minutes = {invalid}\n")

    def test_failure_ladder_defaults_on_and_rejects_a_non_boolean(self):
        self.assertIs(self.load()["failure_ladder"], True)
        self.assertIs(self.load("[loop]\nfailure_ladder = false\n")["failure_ladder"], False)
        with self.assertRaisesRegex(ConfigError, "loop.failure_ladder"):
            self.load('[loop]\nfailure_ladder = "no"\n')

    def test_wait_minutes_defaults_and_rejects_invalid_minutes(self):
        self.assertEqual(self.load()["wait_minutes"], 30)
        for minutes in (0, 45):
            self.assertEqual(self.load(f"[loop]\nwait_minutes = {minutes}\n")["wait_minutes"], minutes)
        for invalid in ("-1", "true", '"soon"', "1.5"):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ConfigError, "loop.wait_minutes"):
                self.load(f"[loop]\nwait_minutes = {invalid}\n")

    def test_example_overrides_only_what_it_names(self):
        config = self.load(EXAMPLE)
        self.assertEqual(config["tiers"]["normal"], ["codex/gpt-6.2-sol/medium", "claude/claude-sonnet-5-5/medium"])
        self.assertEqual(config["tiers"]["hard"], DEFAULT_TIERS["hard"])
        self.assertEqual(config["roles"]["orchestrator"], DEFAULT_ROLES["orchestrator"])
        self.assertEqual(config["accounts"]["first-codex"]["agent"], "codex")
        self.assertEqual(config["limits"]["second-claude"], {"sessions": 3})
        self.assertEqual(config["limits"]["third-antigravity"], {"sessions": {"gemini": 2, "claude": 1}})

    def test_an_account_with_no_configured_cap_gets_the_default_ceiling(self):
        accounts = """[accounts.capped]
agent = "codex"
hosts = ["local"]
[accounts.open]
agent = "codex"
hosts = ["local"]
[accounts.thresholds]
agent = "codex"
hosts = ["local"]
[limits.capped]
sessions = 7
[limits.thresholds]
stop = { weekly = 95 }
"""
        config = self.load(accounts)
        self.assertEqual(config["limits"]["capped"], {"sessions": 7})
        self.assertEqual(config["limits"]["open"], {"sessions": DEFAULT_SESSIONS})
        self.assertEqual(config["limits"]["thresholds"], {"stop": {"weekly": 95}, "sessions": DEFAULT_SESSIONS})
        raised = self.load(accounts + "[seats]\ndefault_sessions = 9\n")
        self.assertEqual(raised["limits"]["open"], {"sessions": 9})
        self.assertEqual(raised["limits"]["capped"], {"sessions": 7})
        for invalid in ("0", "-1", "true", '"4"'):
            with self.subTest(invalid=invalid), self.assertRaises(ConfigError):
                self.load(f"[seats]\ndefault_sessions = {invalid}\n")

    def test_account_limits_validate_an_opus_override_and_zero_capacity(self):
        config = self.load("""[limits.seat]
sessions = 0
opus_as = "claude-fable-example/high"
""")
        self.assertEqual(config["limits"]["seat"], {"sessions": 0, "opus_as": "claude-fable-example/high"})
        for invalid in ('sessions = -1', 'sessions = true', 'opus_as = "one-piece"'):
            with self.subTest(invalid=invalid), self.assertRaises(ConfigError):
                self.load(f"""[limits.seat]
{invalid}
""")

    def test_account_limits_validate_usage_thresholds_and_weighted_capacity(self):
        text = """[limits.seat]
one_session = { session = 85, weekly_above = 90 }
stop = { session = 95 }
model_stop = { "gpt-6.2-sol" = { weekly = 90 } }
capacity = 4
weights = { "gpt-6.2-sol/high" = 2 }
"""
        self.assertEqual(self.load(text)["limits"]["seat"]["one_session"], {"session": 85, "weekly_above": 90})
        for invalid in ('stop = { hourly = 50 }', 'one_session = { session = 101 }', 'stop = 95',
                        'model_stop = { "gpt-6.2-sol" = 90 }', 'capacity = 0', 'weights = { "sol" = 2 }',
                        'weights = { "gpt-6.2-sol/high" = 0 }'):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ConfigError, "limits.seat"):
                self.load(f"[limits.seat]\n{invalid}\n")

    def test_account_limits_accept_and_validate_per_model_family_session_caps(self):
        config = self.load("""[limits]
seat = { sessions = { gemini = 2, claude = 1, gpt = 0 } }
""")
        self.assertEqual(config["limits"]["seat"], {"sessions": {"gemini": 2, "claude": 1, "gpt": 0}})
        for invalid in (
            "sessions = {}",
            "sessions = { gemini = -1 }",
            "sessions = { gemini = true }",
            'sessions = { gemini = "2" }',
            'sessions = { "" = 1 }',
            'sessions = { " gemini" = 1 }',
            "sessions = { gemini = 2, Gemini = 1 }",
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ConfigError):
                self.load(f"[limits.seat]\n{invalid}\n")

    def test_orca_route_defaults_to_no_opt_in_and_refuses_goal_first(self):
        everyone = ["antigravity", "claude", "codex", "grok"]
        loaded = self.load()
        self.assertEqual((loaded["orca_route"], loaded["goal_first"]), ([], everyone))
        empty = self.load("orca_route = []\n")
        self.assertEqual((empty["orca_route"], empty["goal_first"]), ([], everyone))
        opted = self.load('orca_route = ["grok"]\n')
        self.assertEqual(opted["orca_route"], ["grok"])
        self.assertEqual(opted["goal_first"], ["antigravity", "claude", "codex"])
        for text in ('goal_first = ["grok"]\n', 'orca_route = "grok"\n', 'orca_route = ["grock"]\n'):
            with self.subTest(text=text), self.assertRaisesRegex(ConfigError, "orca_route"):
                self.load(text)
        no_grok = '[roles]\naudit_workers = ["claude/claude-haiku-5-5/high"]\n'
        self.assertEqual(self.load(no_grok)["goal_first"], ["antigravity", "claude", "codex"])
        with self.assertRaisesRegex(ConfigError, "orca_route"):
            self.load('orca_route = ["grok"]\n' + no_grok)

    def test_malformed_route_is_refused(self):
        with self.assertRaisesRegex(ConfigError, "'tiers.top'"):
            self.load('[tiers]\ntop = ["claude-opus"]\n')

    def test_host_routes_map_a_key_to_one_paired_environment_and_optional_ssh(self):
        config = self.load('[hosts.build]\nenvironment = "Paired Build"\nssh_alias = "build-ssh"\n')
        self.assertEqual(config["hosts"], {"build": {"environment": "Paired Build", "ssh_alias": "build-ssh"}})
        for invalid in ('ssh_alias = "build-ssh"', 'environment = "local"', 'environment = 5'):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ConfigError, "hosts.build.environment"):
                self.load("[hosts.build]\n" + invalid)

    def test_wsl_environment_is_optional_but_must_name_something(self):
        self.assertEqual(self.load('[hosts.wsl]\nenvironment = "Runner"')["hosts"]["wsl"]["environment"], "Runner")
        for invalid in ('""', "1", '"local"', '" LOCAL "'):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ConfigError, "hosts.wsl.environment"):
                self.load(f"[hosts.wsl]\nenvironment = {invalid}")

    def test_wsl_config_without_orca_environment_and_without_coding_accounts(self):
        config = self.load("""
            [hosts.wsl]
            [accounts.wsl-only]
            hosts = ["wsl"]
            [accounts.shared]
            hosts = ["local", "wsl"]
        """)
        self.assertEqual(config["hosts"]["wsl"], {})
        self.assertNotIn("wsl-only", config["accounts"])
        self.assertEqual(config["accounts"]["shared"]["hosts"], ["local"])

    def test_legacy_wsl_test_slots_are_ignored_with_one_warning(self):
        for value in ("2", "-1", "true", '"2"'):
            with self.subTest(value=value), tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / "config.toml"
                path.write_text(f'[hosts.wsl]\nenvironment = "Runner"\ntest_slots = {value}')
                with self.assertLogs("fleet.config.machine", "WARNING") as log:
                    for _ in range(2):
                        config = load_machine({"FLEET_CONFIG_DIR": folder})
                        self.assertEqual(config["hosts"]["wsl"], {"environment": "Runner"})
                self.assertEqual(len(log.output), 1)
                self.assertIn("Ignoring hosts.wsl.test_slots", log.output[0])

    def test_folder_defaults_to_home_config(self):
        from fleet.config.machine import config_dir

        self.assertEqual(config_dir({}), Path.home() / ".config" / "agentic-loop")
