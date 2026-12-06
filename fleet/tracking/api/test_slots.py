"""Serialize WSL slot admission across the projects served by tracking."""

from time import time

from fleet.loop.decide import DEAD_AGE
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
    cutoff = time() - DEAD_AGE
    with tracking.test_slot_lock:
        holders = tracking.test_slots(expire_before=cutoff)["holders"] if action == "take" else []
        capacity = len(holders) < tracking.test_slot_cap
        try:
            with open_project(tracking.project(repo).database) as store:
                granted = store.change_test_slot(issue, action=action, owner=owner, capacity=capacity, cutoff=cutoff)
        except LeaseNotFound as error:
            raise APIError(404, "Unknown coder lease") from error
        except SessionMismatch as error:
            raise APIError(409, str(error)) from error
    return {"granted": granted and (action == "release" or tracking.test_slot_cap > 0), "holders": holders}
