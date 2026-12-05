"""Reads machine configuration: route tiers, role models, accounts and limits."""

import os
from pathlib import Path

from fleet.config.project import ConfigError, read_toml

CONFIG_DIR_VARIABLE = "FLEET_CONFIG_DIR"

# A route is "agent/model/effort" (Antigravity effort is "-"); tiers run in order and so do the routes inside a tier.
DEFAULT_TIERS = {
    "normal": [
        "codex/gpt-6.2-sol/medium",
        "claude/claude-sonnet-5-5/medium",
        "antigravity/gemini-4-neon-high/-",
    ],
    "hard": [
        "codex/gpt-6.2-sol/xhigh",
        "claude/claude-opus-5-5/medium",
        "antigravity/gemini-4-neon-xhigh/-",
    ],
    "top": [
        "claude/claude-fable-5-2/medium",
        "codex/gpt-6.2-astra/medium",
    ],
}
DEFAULT_ROLES = {
    "planner": "claude/claude-fable-5-2/medium",
    "orchestrator": "claude/claude-opus-5-5/medium",
    "audit_lead": "claude/claude-opus-5-5/medium",
    "audit_workers": [
        "grok/grok-4.7/high",
        "claude/claude-haiku-5-5/high",
        "codex/gpt-6-luna/high",
        # Gemini Carbon high has no known route id; machine config adds it.
    ],
}


def config_dir(environ=os.environ):
    return Path(environ.get(CONFIG_DIR_VARIABLE) or Path.home() / ".config" / "agentic-loop")


def check_route(path, key, route):
    if not isinstance(route, str) or len(route.split("/")) != 3 or "" in route.split("/"):
        raise ConfigError(f"{path}: '{key}' needs routes written agent/model/effort, got {route!r}")


def load_machine(environ=os.environ):
    """Return tiers and roles with the spec defaults, plus accounts and limits, from config.toml."""
    path = config_dir(environ) / "config.toml"
    config = read_toml(path) if path.is_file() else {}
    for key in ("tiers", "roles", "accounts", "limits", "loop"):
        if not isinstance(config.get(key, {}), dict):
            raise ConfigError(f"{path}: '{key}' must be a table")
    tiers = {**DEFAULT_TIERS, **config.get("tiers", {})}
    roles = {**DEFAULT_ROLES, **config.get("roles", {})}
    for name, routes in tiers.items():
        if not isinstance(routes, list) or not routes:
            raise ConfigError(f"{path}: 'tiers.{name}' must be a non-empty list")
        for route in routes:
            check_route(path, f"tiers.{name}", route)
    for name, value in roles.items():
        for route in value if isinstance(value, list) else [value]:
            check_route(path, f"roles.{name}", route)
    limits = config.get("limits", {})
    for name, rule in limits.items():
        key = f"limits.{name}"
        if not isinstance(rule, dict):
            raise ConfigError(f"{path}: '{key}' must be a table")
        if "sessions" in rule and (type(rule["sessions"]) is not int or rule["sessions"] < 0):
            raise ConfigError(f"{path}: '{key}.sessions' must be a nonnegative integer")
        if "opus_as" in rule:
            override = rule["opus_as"]
            if not isinstance(override, str):
                raise ConfigError(f"{path}: '{key}.opus_as' must be a model/effort string")
            check_route(path, f"{key}.opus_as", f"claude/{override}")
    paused = config.get("loop", {}).get("paused", False)
    if type(paused) is not bool:
        raise ConfigError(f"{path}: 'loop.paused' must be a boolean")
    return {
        "tiers": tiers,
        "roles": roles,
        "accounts": config.get("accounts", {}),
        "limits": limits,
        "paused": paused,
    }


def orca_account(machine, name):
    return machine["accounts"].get(name, {}).get("orca_id", name)
