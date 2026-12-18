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
    "release_workflow": (str, list),
    "staging_branch": str,
    "production_branch": str,
    "hosts": dict,
}


PATHSPEC = re.compile(r"[\w+.*?/\[\]-]+")
TASK_PREFIXES = ("task/", "feasibility/")
BATCH_KEYS = ("landing_mode", "landing_batch_prefix", "landing_batch_workflow", "landing_batch_extra_workflows")
WORKFLOW_FILE = re.compile(r"[\w.-]+\.ya?ml")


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


def auto_select(config):
    return config.get("tickets", {}).get("auto_select", True)


def ui_review(config):
    return config.get("tickets", {}).get("ui_review", True)


def load_project(root, *, known_hosts=None, saved_batch=None):
    path = root / "fleet.toml"
    if not path.is_file():
        raise ConfigError(f"{path}: missing")
    config = read_toml(path)
    if saved_batch is not None:
        if (not isinstance(saved_batch, dict) or saved_batch.get("landing_mode") != "batch"
                or not saved_batch.keys() <= set(BATCH_KEYS)):
            raise ConfigError(f"{path}: the saved batch settings are incomplete")
        config = {key: value for key, value in config.items() if key not in BATCH_KEYS} | saved_batch
    for key, kind in REQUIRED.items():
        if key not in config:
            raise ConfigError(f"{path}: missing required key '{key}'")
        kinds = kind if isinstance(kind, tuple) else (kind,)
        if type(config[key]) not in kinds:
            raise ConfigError(f"{path}: '{key}' must be a {' or '.join(each.__name__ for each in kinds)}")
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
    gates = tickets.get("person_gates", []) if isinstance(tickets, dict) else None
    if not isinstance(gates, list) or not all(isinstance(gate, str) and gate.strip() for gate in gates):
        raise ConfigError(f"{path}: 'tickets.person_gates' must list gate names")
    for key, value in (("auto_select", auto_select(config)), ("ui_review", ui_review(config))):
        if not isinstance(value, bool):
            raise ConfigError(f"{path}: 'tickets.{key}' must be true or false")
    custody = config.get("custody", {})
    if not isinstance(custody, dict):
        raise ConfigError(f"{path}: 'custody' must be a table")
    for name, resource in custody.items():
        if not isinstance(resource, dict) or resource.get("host") not in list(config["hosts"]):
            raise ConfigError(f"{path}: 'custody.{name}.host' must name a host in 'hosts'")
        quiet = resource.get("quiet_start", False)
        if not isinstance(quiet, bool) and quiet != "release":
            raise ConfigError(f"{path}: 'custody.{name}.quiet_start' must be true, false or 'release'")
    work_dir = config.get("work_dir")
    if work_dir is not None and (not isinstance(work_dir, str) or not work_dir or Path(work_dir).is_absolute()
                                 or ".." in Path(work_dir).parts):
        raise ConfigError(f"{path}: 'work_dir' must be a folder inside the project")
    _check_release_workflows(path, root, config["release_workflow"])
    _check_batch(path, root, config, saved=saved_batch is not None)
    _check_full_suite(path, config)
    return config


def _check_release_workflows(path, root, workflows):
    if isinstance(workflows, str):
        workflows = [workflows]
    if not workflows or len(set(map(str, workflows))) != len(workflows):
        raise ConfigError(f"{path}: 'release_workflow' must list distinct workflow files")
    folder = root / ".github" / "workflows"
    for name in workflows:
        if not isinstance(name, str) or not WORKFLOW_FILE.fullmatch(name) or not (folder / name).is_file():
            raise ConfigError(f"{path}: 'release_workflow' names {name!r}, which is not a file in .github/workflows")


def check_landing_owners(configs):
    batch = {config["repository"].casefold() for config in configs if config.get("landing_mode") == "batch"}
    repos = [config["repository"].casefold() for config in configs]
    if taken := next((repo for repo in repos if repo in batch and repos.count(repo) > 1), None):
        raise ConfigError(f"more than one project lands {taken}. A repository in batch mode needs exactly one")


def _check_batch(path, root, config, *, saved=False):
    def listed(name):
        return bool(WORKFLOW_FILE.fullmatch(name)) and (saved or (root / ".github" / "workflows" / name).is_file())

    mode = config.get("landing_mode", "serial")
    if mode not in ("serial", "batch"):
        raise ConfigError(f"{path}: 'landing_mode' must be \"serial\" or \"batch\"")
    if mode == "batch" and not {"landing_batch_prefix", "landing_batch_workflow"} <= config.keys():
        raise ConfigError(f"{path}: 'landing_mode' batch needs 'landing_batch_prefix' and 'landing_batch_workflow'")
    if "landing_batch_prefix" not in config and "landing_batch_workflow" not in config:
        if "landing_batch_extra_workflows" in config:
            raise ConfigError(f"{path}: 'landing_batch_extra_workflows' needs both batch settings")
        return
    prefix = config.get("landing_batch_prefix")
    if (not isinstance(prefix, str) or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_./-]*", prefix)
            or ".." in prefix or any(not part or part.startswith(".") or part.endswith((".", ".lock"))
                                     for part in prefix.removesuffix("/").split("/"))):
        raise ConfigError(f"{path}: 'landing_batch_prefix' must be a branch prefix paired with 'landing_batch_workflow'")
    protected = (config["base_branch"], config["staging_branch"], config["production_branch"])
    taken = (*TASK_PREFIXES, *(f"{name}/" for name in protected))
    if mode == "batch" and (prefix.startswith(taken) or any(name.startswith(prefix) for name in (*TASK_PREFIXES, *protected))):
        raise ConfigError(f"{path}: 'landing_batch_prefix' overlaps a task, base, staging or production branch")
    workflow = config.get("landing_batch_workflow")
    if not isinstance(workflow, str) or not listed(workflow):
        raise ConfigError(f"{path}: 'landing_batch_workflow' must name an existing workflow in .github/workflows")
    if "landing_batch_extra_workflows" not in config:
        return
    extras = config["landing_batch_extra_workflows"]
    if not isinstance(extras, dict) or not extras or any(
            name == workflow or not listed(name)
            or not isinstance(specs, list) or not specs
            or not all(isinstance(spec, str) and is_pathspec(spec) for spec in specs)
            for name, specs in extras.items()):
        raise ConfigError(f"{path}: 'landing_batch_extra_workflows' must map other existing workflow files "
                          "in .github/workflows to repository-relative path globs")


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
