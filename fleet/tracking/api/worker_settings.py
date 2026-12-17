import json
from contextlib import nullcontext
from hashlib import sha256
from time import time

from fleet.accounts.worker_limits import project_choices, selections, worker_id, workers
from fleet.config import machine
from fleet.config.project import ConfigError
from fleet.config.worker_settings import account_settings, read_overrides, save_settings, updated_settings
from fleet.orca.custody import host_lock
from fleet.store import open_project, ticket_capacity

from .state import APIError


def settings_view(machine, projects, overrides, leases, active):
    accounts = dict(account_settings(machine, overrides))
    rows = workers(leases, accounts, time())
    deferred, _ = project_choices(overrides["projects"], active, rows, set(overrides.get("project_handoffs", [])))
    selected, _ = selections(accounts, rows, set(overrides.get("handoffs", [])), deferred)
    view = {
        "baseline": {name: machine["limits"][name]["sessions"] for name in accounts},
        "accounts": accounts,
        "projects": {repo: overrides["projects"].get(repo) for repo in projects},
        "workers": rows,
        "active": active,
        "project_handoffs": sorted(deferred),
        "handoffs": sorted(selected),
    }
    return {**view, "revision": sha256(json.dumps(view, sort_keys=True).encode()).hexdigest()}


def check_project_handoff(store, repo, lease):
    try:
        current = machine.load_machine()
    except (ConfigError, OSError) as error:
        raise APIError(503, "Cannot verify the current project handoff settings.") from error
    leases = store.list_leases()
    active = {repo: len(ticket_capacity.active(store.ticket_rounds(repo), leases))}
    rows = workers(leases, current.get("worker_accounts", {}), time())
    chosen, _ = project_choices(current["project_limits"], active, rows, current.get("project_handoffs", set()))
    if (current["paused"] or not lease or worker_id(lease) not in chosen or store.pending_control(lease.issue)):
        raise APIError(409, "Project handoff no longer available. Keep the session and check Fleet settings.")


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
            leases, active = [], {}
            for name, project in projects.items():
                with open_project(project.database, accounts=baseline["accounts"]) as store:
                    current = store.list_leases()
                    active[name] = len(ticket_capacity.active(store.ticket_rounds(name), current))
                    leases.extend(current)
            view = settings_view(baseline, projects, overrides, leases, active)
        except (ConfigError, OSError) as error:
            raise APIError(503, "Check config.toml and worker-settings.json on the Fleet host.") from error
        if body is not None:
            if body.get("revision") != view["revision"]:
                raise APIError(409, "Settings or running workers changed. Reload to review the current choices.")
            try:
                overrides = updated_settings(overrides, view, body)
            except ValueError as error:
                raise APIError(400, str(error)) from error
            ids, project_ids = overrides["handoffs"], overrides["project_handoffs"]
            if not all(isinstance(group, list) and all(isinstance(key, str) for key in group) for group in (ids, project_ids)):
                raise APIError(400, "Expected a list of workers to hand off.")
            deferred, needed = project_choices(body["projects"], active, view["workers"], set(project_ids))
            selected, missing = selections(body["accounts"], view["workers"], set(ids), deferred)
            if needed or len(deferred) != len(project_ids) or missing or len(selected) != len(ids):
                raise APIError(400, "Select exactly the excess workers for each limit.")
            save_settings(path, overrides)
            view = settings_view(baseline, projects, overrides, leases, active)
    handler.send_json({**view, "writable": writable})
