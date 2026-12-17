import json
from pathlib import Path
from tempfile import NamedTemporaryFile

from .project import ConfigError


class WorkerSettingsError(ConfigError):
    pass


def valid_limit(value):
    return type(value) is int and 0 <= value <= 2**53 - 1


def valid_sessions(value, baseline, *, partial=False):
    if isinstance(baseline, int):
        return valid_limit(value)
    return (isinstance(value, dict) and (value.keys() <= baseline.keys() if partial else value.keys() == baseline.keys())
            and all(valid_limit(limit) for limit in value.values()))


def read_overrides(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"accounts": {}, "projects": {}}
    except (ValueError, RecursionError, OSError) as error:
        raise WorkerSettingsError("Cannot read worker-settings.json") from error
    if (not isinstance(data, dict) or not {"accounts", "projects"} <= data.keys() <= {"accounts", "projects", "handoffs", "project_handoffs"}
            or not all(isinstance(data[key], dict) for key in ("accounts", "projects"))
            or not all(isinstance(data.get(key, []), list) and all(isinstance(i, str) for i in data.get(key, []))
                       for key in ("handoffs", "project_handoffs"))
            or not all(valid_limit(limit) for limit in data["projects"].values())):
        raise WorkerSettingsError("Invalid worker-settings.json")
    return data


def account_settings(machine, overrides):
    for name in machine["accounts"]:
        if name == "local_host":
            continue
        baseline = machine["limits"][name]["sessions"]
        change = overrides["accounts"].get(name, {})
        if (not isinstance(change, dict) or change.keys() - {"enabled", "sessions"}
                or type(change.get("enabled", True)) is not bool
                or "sessions" in change and not valid_sessions(change["sessions"], baseline, partial=True)):
            raise WorkerSettingsError("Invalid worker account override in worker-settings.json")
        sessions = change.get("sessions", baseline)
        if isinstance(baseline, dict):
            sessions = baseline | sessions
        yield name, {"enabled": change.get("enabled", True), "sessions": sessions}


def apply_settings(machine, path):
    overrides = read_overrides(path)
    accounts = dict(account_settings(machine, overrides))
    if "handoffs" in overrides or "project_handoffs" in overrides:
        machine["worker_accounts"] = accounts
        machine["worker_handoffs"] = set(overrides.get("handoffs", []))
        machine["project_handoffs"] = set(overrides.get("project_handoffs", []))
    for name, account in accounts.items():
        machine["limits"][name]["sessions"] = account["sessions"] if account["enabled"] else 0
    machine["project_limits"] = overrides["projects"]
    return machine


def updated_settings(overrides, view, body):
    accounts, projects = body.get("accounts"), body.get("projects")
    if (body.keys() != {"revision", "accounts", "projects", "handoffs", "project_handoffs"} or not isinstance(accounts, dict)
            or accounts.keys() != view["accounts"].keys() or not isinstance(projects, dict)
            or projects.keys() != view["projects"].keys()
            or not all(limit is None or valid_limit(limit) for limit in projects.values())):
        raise ValueError("Use the listed accounts and projects and whole, nonnegative limits.")
    changes = {}
    for name, account in accounts.items():
        baseline = view["baseline"][name]
        if (not isinstance(account, dict) or account.keys() != {"enabled", "sessions"}
                or type(account["enabled"]) is not bool or not valid_sessions(account["sessions"], baseline)):
            raise ValueError("Use the configured model families and whole, nonnegative worker limits.")
        change = {} if account["enabled"] else {"enabled": False}
        if (sessions := account["sessions"]) != baseline:
            change["sessions"] = ({k: v for k, v in sessions.items() if v != baseline[k]}
                                  if isinstance(sessions, dict) else sessions)
        if change:
            changes[name] = change
    limits = overrides["projects"] | projects
    return {"accounts": changes, "projects": {repo: n for repo, n in limits.items() if n is not None},
            "handoffs": body["handoffs"], "project_handoffs": body["project_handoffs"]}


def save_settings(path, data):
    file = NamedTemporaryFile("w", dir=path.parent, delete=False, encoding="utf-8")
    temporary = Path(file.name)
    try:
        with file:
            json.dump(data, file, sort_keys=True)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
