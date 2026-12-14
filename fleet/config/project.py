import re
import tomllib
from pathlib import Path, PureWindowsPath

NEWLY_RED_LIMIT = 10
DAILY_TICKET_CAP = 20

REQUIRED = {
    "repository": str,
    "board": int,
    "base_branch": str,
    "task_ci_workflow": str,
    "release_workflow": str,
    "staging_branch": str,
    "production_branch": str,
    "hosts": dict,
}


PATHSPEC = re.compile(r"[\w+.*?/\[\]-]+")


class ConfigError(ValueError):
    pass


def is_pathspec(entry):
    return bool(PATHSPEC.fullmatch(entry)) and not entry.startswith("/") and ".." not in entry.split("/")


def read_toml(path):
    try:
        with open(path, "rb") as file:
            return tomllib.load(file)
    except tomllib.TOMLDecodeError as error:
        raise ConfigError(f"{path}: {error}") from error


def load_project(root, *, known_hosts=None):
    path = root / "fleet.toml"
    if not path.is_file():
        raise ConfigError(f"{path}: missing")
    config = read_toml(path)
    for key, kind in REQUIRED.items():
        if key not in config:
            raise ConfigError(f"{path}: missing required key '{key}'")
        if type(config[key]) is not kind:
            raise ConfigError(f"{path}: '{key}' must be a {kind.__name__}")
    if not config["hosts"]:
        raise ConfigError(f"{path}: 'hosts' needs at least one host")
    for name, host in config["hosts"].items():
        if not isinstance(host, dict) or not isinstance(host.get("checkout"), str):
            raise ConfigError(f"{path}: missing required key 'hosts.{name}.checkout'")
        if known_hosts is not None and name not in known_hosts:
            raise ConfigError(f"{path}: unknown host {name!r}; configure hosts.{name}.environment in machine config")
    for key in ("size_ceilings", "pr_ci_workflow", "metadata_check"):
        if not isinstance(config.get(key, ""), str):
            raise ConfigError(f"{path}: '{key}' must be a str")
    allowed = config.get("landing_allow_paths", [])
    if not isinstance(allowed, list) or any(
        not isinstance(name, str) or not name or Path(name).is_absolute() or PureWindowsPath(name).drive
        or "." in (name, Path(name).as_posix()) or ".." in Path(name).parts or "\\" in name or "\x00" in name
        for name in allowed
    ):
        raise ConfigError(f"{path}: 'landing_allow_paths' must list repository-relative file paths")
    tickets = config.get("tickets", {})
    for key in ("always_allowed", "name_in_pr_body"):
        entries = tickets.get(key, []) if isinstance(tickets, dict) else None
        if not isinstance(entries, list) or not all(isinstance(entry, str) and is_pathspec(entry) for entry in entries):
            raise ConfigError(f"{path}: 'tickets.{key}' must list repository-relative pathspecs")
    custody = config.get("custody", {})
    if not isinstance(custody, dict):
        raise ConfigError(f"{path}: 'custody' must be a table")
    for name, resource in custody.items():
        if not isinstance(resource, dict) or resource.get("host") not in list(config["hosts"]):
            raise ConfigError(f"{path}: 'custody.{name}.host' must name a host in 'hosts'")
    work_dir = config.get("work_dir")
    if work_dir is not None and (not isinstance(work_dir, str) or not work_dir or Path(work_dir).is_absolute()
                                 or ".." in Path(work_dir).parts):
        raise ConfigError(f"{path}: 'work_dir' must be a folder inside the project")
    _check_full_suite(path, config)
    return config


def _check_full_suite(path, config):
    if "full_suite" not in config:
        return
    suite = config["full_suite"]
    command = suite.get("command") if isinstance(suite, dict) else None
    if not isinstance(command, list) or not command or not all(isinstance(part, str) and part for part in command):
        raise ConfigError(f"{path}: 'full_suite.command' must be a non-empty list of strings")
    for key, default in (("timeout_minutes", 60), ("newly_red_limit", NEWLY_RED_LIMIT),
                         ("daily_ticket_cap", DAILY_TICKET_CAP), ("not_run_escalation", 2)):
        value = suite.get(key, default)
        if type(value) is not int or value < 1:
            raise ConfigError(f"{path}: 'full_suite.{key}' must be a positive integer")
    for key in ("milestone", "parent"):
        if not isinstance(suite.get(key, ""), str):
            raise ConfigError(f"{path}: 'full_suite.{key}' must be a str")
    if "wsl" not in config["hosts"]:
        raise ConfigError(f"{path}: 'full_suite' needs 'hosts.wsl.checkout'")
