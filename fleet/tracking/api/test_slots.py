"""Accept legacy test slot requests during the compatibility release."""

from fleet.store import LeaseNotFound, SessionMismatch, open_project

from .leases import OWNER_FIELDS, require_text
from .state import APIError


def write_test_slot(tracking, repo, issue, body):
    action = body.get("action")
    if action not in ("take", "release") or body.keys() != OWNER_FIELDS | {"action"}:
        raise APIError(400, "Expected a test-slot action and coder session")
    owner = {key: body[key] for key in OWNER_FIELDS}
    for key, value in owner.items():
        require_text(value, key)
    try:
        with open_project(tracking.project(repo).database) as store, store.owned_lease(issue, "coder", **owner):
            return {"granted": action == "release", "holders": []}
    except LeaseNotFound as error:
        raise APIError(404, "Unknown coder lease") from error
    except SessionMismatch as error:
        raise APIError(409, str(error)) from error
