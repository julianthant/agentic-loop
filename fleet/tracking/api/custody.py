from fleet.config.machine import load_machine
from fleet.config.project import ConfigError, load_project
from fleet.loop.decide import held_or_nonwork
from fleet.loop.run.inputs import read_ticket
from fleet.store import LeaseNotFound, SessionMismatch, custody, open_project

from .leases import OWNER_FIELDS, require_text
from .state import APIError


def resources(project):
    try:
        return load_project(project.database.parent.parent).get("custody", {})
    except (ConfigError, OSError) as error:
        raise APIError(503, "Project fleet.toml unavailable") from error


def read_custody(tracking, repo):
    project = tracking.project(repo)
    named = resources(project)
    with open_project(project.database) as store:
        listed = [{"resource": name, "host": entry["host"], "retired": False, **custody.listing(store, name)}
                  for name, entry in named.items()]
        listed += [{"resource": name, "host": None, "retired": True, **custody.listing(store, name)}
                   for name in custody.named(store) if name not in named]
        return {"resources": listed}


def write_custody(tracking, repo, issue, body):
    action = body.get("action")
    operator = issue is None
    fields = {"action", "resource"} | ({"owner"} if operator else OWNER_FIELDS)
    if operator and action == "take":
        fields.add("reason")
    if action not in ("take", "started", "release") or body.keys() != fields:
        raise APIError(400, "Expected a custody action, resource and owner")
    for key in fields:
        require_text(body[key], key)
    if operator:
        if body["owner"] != "operator":
            raise APIError(400, "Expected operator ownership")
        issue = custody.OPERATOR
    project, resource = tracking.project(repo), body["resource"]
    named = resources(project)
    if resource not in named and not _involved(project, resource, issue):
        raise APIError(404, f"Unknown custody resource {resource!r}; fleet.toml names: {', '.join(named) or 'none'}")
    owner = {} if operator else {key: body[key] for key in OWNER_FIELDS}
    try:
        with open_project(project.database) as store:
            if action == "take":
                entry = named.get(resource, {})
                options = {"acquire": resource in named, "budget": custody.budget_minutes(entry)}
                if operator:
                    result = custody.operator_take(store, resource, body["reason"], **options)
                else:
                    with tracking.cards.lock_for(repo, issue):
                        _check_take(tracking, repo, issue)
                        result = custody.take(store, resource, issue, **options, **owner)
                if not (result.get("fresh") and named.get(resource, {}).get("quiet_start") is True):
                    return result
                result["quiet_start"] = True
            elif action == "started":
                if operator:
                    custody.operator_started(store, resource)
                else:
                    custody.started(store, resource, issue, **owner)
                result = {"started": True}
            else:
                if operator:
                    custody.operator_release(store, resource)
                else:
                    custody.release(store, resource, issue, **owner)
                result = {"released": True}
    except LeaseNotFound as error:
        raise APIError(404, "Unknown coder lease") from error
    except (SessionMismatch, custody.NotHolder) as error:
        raise APIError(409, str(error)) from error
    if tracking.accounts is not None:
        tracking.accounts.request_check("loop", follow_up=True)
    return result


def _check_take(tracking, repo, issue):
    sample = tracking.issue(repo, issue, comments=False, fresh=True, caller="custody")
    row = sample.get("data")
    if sample.get("stale") or not isinstance(row, dict):
        raise APIError(503, "Ticket state unavailable")
    ticket, _ = read_ticket(row)
    if not ticket.open or held_or_nonwork(ticket):
        raise APIError(409, "The ticket must be open and eligible to take custody")
    try:
        configured_pause = load_machine()["paused"]
    except ConfigError as error:
        raise APIError(503, "Machine configuration unavailable") from error
    loop_result = tracking.check_state("loop")["result"] or {}
    if configured_pause or loop_result.get("paused"):
        raise APIError(409, "The Fleet loop is paused")


def _involved(project, resource, issue):
    with open_project(project.database) as store:
        return custody.involved(store, resource, issue)
