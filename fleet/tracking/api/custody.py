from fleet.config.project import ConfigError, load_project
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
    if action not in ("take", "release") or body.keys() != OWNER_FIELDS | {"action", "resource"}:
        raise APIError(400, "Expected a custody action, resource and coder session")
    for key in OWNER_FIELDS | {"resource"}:
        require_text(body[key], key)
    project, resource = tracking.project(repo), body["resource"]
    named = resources(project)
    if resource not in named and not _involved(project, resource, issue):
        raise APIError(404, f"Unknown custody resource {resource!r}; fleet.toml names: {', '.join(named) or 'none'}")
    owner = {key: body[key] for key in OWNER_FIELDS}
    try:
        with open_project(project.database) as store:
            if action == "take":
                return custody.take(store, resource, issue, acquire=resource in named, **owner)
            custody.release(store, resource, issue, **owner)
    except LeaseNotFound as error:
        raise APIError(404, "Unknown coder lease") from error
    except (SessionMismatch, custody.NotHolder) as error:
        raise APIError(409, str(error)) from error
    if tracking.accounts is not None:
        tracking.accounts.request_check("loop", follow_up=True)
    return {"released": True}


def _involved(project, resource, issue):
    with open_project(project.database) as store:
        return custody.involved(store, resource, issue)
