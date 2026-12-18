import logging
import os
import re
from datetime import date
from functools import cache
from pathlib import Path

from fleet.config.project import ConfigError, read_toml
from fleet.config.worker_settings import apply_settings

WSL_HOST = "wsl"
CONFIG_DIR_VARIABLE = "FLEET_CONFIG_DIR"
DEFAULT_SESSIONS = 4
DEFAULT_PARK_MINUTES = {"claude": 55, "codex": 23 * 60}
DEFAULT_GATE_HOLD_MINUTES = 120
DEFAULT_WAIT_MINUTES = 30
DEFAULT_SPLIT = {"hard": 2, "top": 2, "normal": 1, "reviewer": 1, "advisor": 1, "orchestrator": 2, "planner": 2}
UNLEASED_ROLES = ("orchestrator", "planner")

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
    ],
}


def paired_wsl(environment):
    return (isinstance(environment, str) and bool(environment) and environment.isprintable()
            and environment == environment.strip() and environment.casefold() != "local")


def config_dir(environ=os.environ):
    return Path(environ.get(CONFIG_DIR_VARIABLE) or Path.home() / ".config" / "agentic-loop")


def check_route(path, key, route):
    if not isinstance(route, str) or len(route.split("/")) != 3 or "" in route.split("/"):
        raise ConfigError(f"{path}: '{key}' needs routes written agent/model/effort, got {route!r}")


def _check_thresholds(path, key, thresholds):
    if not isinstance(thresholds, dict) or not thresholds or not all(
            window in ("session", "weekly", "session_above", "weekly_above") and type(limit) in (int, float) and 0 <= limit <= 100
            for window, limit in thresholds.items()):
        raise ConfigError(f"{path}: '{key}' must map session, weekly, session_above or weekly_above to a percentage from 0 to 100")


def _check_sessions(path, key, value):
    if type(value) is int and value >= 0:
        return
    if (
        isinstance(value, dict)
        and value
        and all(
            isinstance(family, str) and family.strip() and family == family.strip()
            and type(cap) is int and cap >= 0
            for family, cap in value.items()
        )
        and len({family.casefold() for family in value}) == len(value)
    ):
        return
    raise ConfigError(
        f"{path}: '{key}' must be a nonnegative integer or a non-empty table of model-family caps"
    )


def _read_split(path, table, roles):
    unleased = table.get("unleased", ["orchestrator"])
    if not isinstance(unleased, list) or not all(name in UNLEASED_ROLES for name in unleased):
        raise ConfigError(f"{path}: 'split.unleased' must list orchestrator or planner sessions")
    weights = {name: value for name, value in table.items() if name != "unleased"}
    if not all(name in DEFAULT_SPLIT and type(value) is int and value >= 0 for name, value in weights.items()):
        raise ConfigError(f"{path}: 'split' maps {', '.join(DEFAULT_SPLIT)} to nonnegative integers")
    weights = DEFAULT_SPLIT | weights
    base = {}
    for name in unleased:
        agent = roles[name].split("/")[0]
        base[agent] = base.get(agent, 0) + weights[name]
    return weights | {"base": base}


@cache
def _warn_retired_test_slots(path):
    logging.getLogger(__name__).warning("Ignoring hosts.wsl.test_slots in %s. WSL runs only the full-suite runner.", path)


def load_machine(environ=os.environ):
    return apply_settings(machine_baseline(environ), config_dir(environ) / "worker-settings.json")


def machine_baseline(environ=os.environ):
    path = config_dir(environ) / "config.toml"
    try:
        config = read_toml(path)
    except FileNotFoundError:
        config = {}
    for key in ("tiers", "roles", "accounts", "limits", "loop", "hosts", "seats", "split", "tracking"):
        if not isinstance(config.get(key, {}), dict):
            raise ConfigError(f"{path}: '{key}' must be a table")
    hourly_limits = {}
    tracking = config.get("tracking", {})
    if "rest_hourly_limit" in tracking:
        limit = tracking["rest_hourly_limit"]
        if type(limit) is not int or limit < 1:
            raise ConfigError(f"{path}: 'tracking.rest_hourly_limit' must be a positive integer")
        hourly_limits["rest"] = limit
    tiers = {**DEFAULT_TIERS, **config.get("tiers", {})}
    roles = {**DEFAULT_ROLES, **config.get("roles", {})}
    for name, routes in tiers.items():
        if not isinstance(routes, list) or not routes:
            raise ConfigError(f"{path}: 'tiers.{name}' must be a non-empty list")
        for route in routes:
            check_route(path, f"tiers.{name}", route)
    for name, value in roles.items():
        if name in UNLEASED_ROLES:
            check_route(path, f"roles.{name}", value)
        for route in value if isinstance(value, list) else [value]:
            check_route(path, f"roles.{name}", route)
    limits = config.get("limits", {})
    for name, rule in limits.items():
        key = f"limits.{name}"
        if not isinstance(rule, dict):
            raise ConfigError(f"{path}: '{key}' must be a table")
        if "sessions" in rule:
            _check_sessions(path, f"{key}.sessions", rule["sessions"])
        if "opus_as" in rule:
            override = rule["opus_as"]
            if not isinstance(override, str):
                raise ConfigError(f"{path}: '{key}.opus_as' must be a model/effort string")
            check_route(path, f"{key}.opus_as", f"claude/{override}")
        if "fill_weekly_by" in rule:
            try:
                date.fromisoformat(str(rule["fill_weekly_by"]))
            except ValueError:
                raise ConfigError(f"{path}: '{key}.fill_weekly_by' must be a YYYY-MM-DD date") from None
        for name in ("stop", "one_session"):
            if name in rule:
                _check_thresholds(path, f"{key}.{name}", rule[name])
        models = rule.get("model_stop", {})
        if not isinstance(models, dict):
            raise ConfigError(f"{path}: '{key}.model_stop' must be a table of models")
        for model, thresholds in models.items():
            _check_thresholds(path, f"{key}.model_stop.{model}", thresholds)
        if "capacity" in rule and (type(rule["capacity"]) is not int or rule["capacity"] < 1):
            raise ConfigError(f"{path}: '{key}.capacity' must be a positive integer")
        weights = rule.get("weights", {})
        if not isinstance(weights, dict) or not all(
                len(route.split("/")) == 2 and "" not in route.split("/") and type(weight) is int and weight > 0
                for route, weight in weights.items()):
            raise ConfigError(f"{path}: '{key}.weights' must map model/effort to a positive integer")
    agents = {route.split("/")[0] for value in [*tiers.values(), *roles.values()]
              for route in (value if isinstance(value, list) else [value])}
    if "goal_first" in config:
        raise ConfigError(f"{path}: 'goal_first' is removed; name the Orca route with 'orca_route'")
    orca_route = config.get("orca_route", [])
    if not isinstance(orca_route, list) or not all(
            isinstance(agent, str) and agent in agents for agent in orca_route):
        raise ConfigError(f"{path}: 'orca_route' must list agents that a tier or role route names: {sorted(agents)}")
    orca_route = list(orca_route)
    goal_first = sorted(agents - set(orca_route))
    loop = config.get("loop", {})
    parking = loop.get("park_minutes", {})
    if not isinstance(parking, dict) or not all(
            agent in agents and type(minutes) is int and minutes >= 0 for agent, minutes in parking.items()):
        raise ConfigError(f"{path}: 'loop.park_minutes' must map configured agents to nonnegative minutes")
    gate_hold = loop.get("gate_hold_minutes", DEFAULT_GATE_HOLD_MINUTES)
    if type(gate_hold) is not int or gate_hold < 0:
        raise ConfigError(f"{path}: 'loop.gate_hold_minutes' must be a nonnegative integer")
    wait = loop.get("wait_minutes", DEFAULT_WAIT_MINUTES)
    if type(wait) is not int or wait < 0:
        raise ConfigError(f"{path}: 'loop.wait_minutes' must be a nonnegative integer")
    paused = loop.get("paused", False)
    if type(paused) is not bool:
        raise ConfigError(f"{path}: 'loop.paused' must be a boolean")
    failure_ladder = loop.get("failure_ladder", True)
    if type(failure_ladder) is not bool:
        raise ConfigError(f"{path}: 'loop.failure_ladder' must be a boolean")
    accounts = config.get("accounts", {})
    local_host = accounts.get("local_host", "local")
    if not isinstance(local_host, str) or not local_host.strip() or local_host == WSL_HOST:
        raise ConfigError(f"{path}: 'accounts.local_host' must name the local host")
    hosts = config.get("hosts", {})
    environments = {"local"}
    for name, target in hosts.items():
        key = f"hosts.{name}"
        if name == local_host:
            raise ConfigError(f"{path}: '{key}' is the local host and cannot have a remote mapping")
        if name == WSL_HOST:
            if not isinstance(target, dict):
                raise ConfigError(f"{path}: '{key}' must be a table")
            if "test_slots" in target:
                _warn_retired_test_slots(path)
                del target["test_slots"]
            if "environment" in target and not paired_wsl(target["environment"]):
                raise ConfigError(f"{path}: '{key}.environment' must name a paired Orca environment")
            continue
        environment = target.get("environment") if isinstance(target, dict) else None
        if (not isinstance(environment, str) or not environment.isprintable() or environment != environment.strip()
                or environment.casefold() in environments):
            raise ConfigError(f"{path}: '{key}.environment' must name a distinct paired Orca environment")
        environments.add(environment.casefold())
        alias = target.get("ssh_alias")
        if alias is not None and (not isinstance(alias, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", alias)):
            raise ConfigError(f"{path}: '{key}.ssh_alias' must be an SSH host alias")
    default_sessions = config.get("seats", {}).get("default_sessions", DEFAULT_SESSIONS)
    if type(default_sessions) is not int or default_sessions < 1:
        raise ConfigError(f"{path}: 'seats.default_sessions' must be a positive integer")
    limits = {**limits, **{name: {**limits.get(name, {}), "sessions": default_sessions} for name in accounts
                           if name != "local_host" and "sessions" not in limits.get(name, {})}}
    accounts = accounts.copy()
    for name, account in tuple(accounts.items()):
        account_hosts = account.get("hosts") if isinstance(account, dict) else None
        if isinstance(account_hosts, list) and WSL_HOST in account_hosts:
            shared_hosts = [host for host in account_hosts if host != WSL_HOST]
            if shared_hosts:
                accounts[name] = {**account, "hosts": shared_hosts}
            else:
                del accounts[name]
    return {
        "hourly_limits": hourly_limits,
        "tiers": tiers,
        "roles": roles,
        "accounts": accounts,
        "limits": limits,
        "paused": paused,
        "failure_ladder": failure_ladder,
        "park_minutes": DEFAULT_PARK_MINUTES | parking,
        "gate_hold_minutes": gate_hold,
        "wait_minutes": wait,
        "hosts": hosts,
        "goal_first": goal_first,
        "orca_route": orca_route,
        "split": _read_split(path, config.get("split", {}), roles),
    }


def orca_target(machine, host):
    if host == machine["accounts"].get("local_host", "local"):
        return {"environment": "local"}
    if host == WSL_HOST:
        raise ConfigError("WSL is a test host")
    target = machine.get("hosts", {}).get(host)
    if target is None:
        raise ConfigError(f"unknown host {host!r}; configure hosts.{host}.environment in machine config")
    return {"environment": target["environment"], "ssh_alias": target.get("ssh_alias")}


def orca_account(machine, name):
    return machine["accounts"].get(name, {}).get("orca_id", name)


def tier_routes(tiers, tier, kind):
    routes = tuple(tiers.get(tier, ()))
    return tuple(route for route in routes if route.startswith("claude/")) if kind.casefold() == "ui" else routes
