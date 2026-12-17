import json
from contextlib import nullcontext
from hashlib import sha256
from time import time

from fleet.accounts.worker_limits import selections, workers
from fleet.config import machine
from fleet.config.project import ConfigError
from fleet.config.worker_settings import account_settings, read_overrides, save_settings, updated_settings
from fleet.orca.custody import host_lock
from fleet.store import open_project

from .state import APIError


def settings_view(machine, projects, overrides, leases):
    accounts = dict(account_settings(machine, overrides))
    rows = workers(leases, accounts, time())
    selected, _ = selections(accounts, rows, set(overrides.get("handoffs", [])))
    view = {
        "baseline": {name: machine["limits"][name]["sessions"] for name in accounts},
        "accounts": accounts,
        "projects": {repo: overrides["projects"].get(repo) for repo in projects},
        "workers": rows,
        "handoffs": sorted(selected),
    }
    return {**view, "revision": sha256(json.dumps(view, sort_keys=True).encode()).hexdigest()}


def worker_settings(handler, projects, repo, params, writable):
    if repo is not None or params:
        raise APIError(400, "Worker settings apply across projects")
    body = None
    if handler.command == "POST":
        handler.authorize_operator()
        body = handler.body()
    path = machine.config_dir() / "worker-settings.json"
    with host_lock("worker-settings") if body is not None else nullcontext():
        try:
            baseline = machine.machine_baseline()
            overrides = read_overrides(path)
            leases = []
            for project in projects.values():
                with open_project(project.database, accounts=baseline["accounts"]) as store:
                    leases.extend(store.list_leases())
            view = settings_view(baseline, projects, overrides, leases)
        except (ConfigError, OSError) as error:
            raise APIError(503, "Check config.toml and worker-settings.json on the Fleet host.") from error
        if body is not None:
            if body.get("revision") != view["revision"]:
                raise APIError(409, "Settings or running workers changed. Reload to review the current choices.")
            try:
                overrides = updated_settings(overrides, view, body)
            except ValueError as error:
                raise APIError(400, str(error)) from error
            ids = overrides["handoffs"]
            if not isinstance(ids, list) or not all(isinstance(key, str) for key in ids):
                raise APIError(400, "Expected a list of workers to hand off.")
            selected, missing = selections(body["accounts"], view["workers"], set(ids))
            if missing or len(selected) != len(ids):
                raise APIError(400, "Select exactly the excess workers for each limit.")
            save_settings(path, overrides)
            view = settings_view(baseline, projects, overrides, leases)
    handler.send_json({**view, "writable": writable})
