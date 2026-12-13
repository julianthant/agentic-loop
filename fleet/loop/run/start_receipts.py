from fleet.orca.adapter import OrcaError, retry_id
from fleet.orca.custody import host_lock
from fleet.orca.failure import discovery_retry, opened_terminals
from fleet.store import seats


def start_status(orca, request):
    command = ("orchestration", "request-show", "--request", str(request), "--full")
    status = orca.call(*command)
    host = getattr(orca, "environment", None)
    if status.get("state") == "absent" and host not in (None, "local"):
        return orca.call(*command, "--on", host)
    return status


def read_record(orca, issued, saved):
    return read_request(orca, retry_id(issued), saved)


def read_request(orca, request, saved):
    if saved and saved.get("operation"):
        return "unresolved", None
    try:
        status = start_status(orca, request)
        receipt = status.get("receipt") or {}
        if (saved and saved["route"].startswith("codex/")
                and (status.get("state"), status.get("method")) == ("completed", "orchestration.workerStart")
                and (receipt.get("state"), receipt.get("turnStart")) == ("outcome_unknown", "unobserved")):
            kind, found = worker_record(start_status(orca, discovery_retry(request)))
            return (kind, found) if kind == "accepted" else ("unresolved", None)
        return worker_record(status)
    except (OrcaError, OSError):
        return "unresolved", None


def worker_record(status):
    status = status or {}
    receipt = status.get("receipt") or {}
    if (status.get("state"), status.get("method")) == ("completed", "orchestration.workerStart"):
        dispatch = receipt.get("dispatchId")
        state = receipt.get("state") or receipt.get("status")
        terminals = [effect["id"] for effect in receipt.get("effects") or []
                     if effect.get("kind") == "terminal" and effect.get("role") == "agent" and effect.get("id")]
        if (dispatch and len(terminals) == 1 and state not in {"starting", "outcome_unknown", "failed"}
                and receipt.get("turnStart") != "unobserved"):
            return "accepted", {"dispatch": dispatch, "terminal": terminals[0], "pane": receipt.get("paneKey"),
                                "account": receipt.get("accountId"),
                                "execution_host": receipt.get("executionHostId")}
        if not dispatch and state == "failed" and not opened_terminals(receipt):
            return "unissued", None
        return "unresolved", None
    if status.get("state") == "absent":
        return "absent", None
    return "unresolved", None


def expire_starts(orcas, accounts, down, now):
    for key, saved in accounts.reservations(seats.stale_starts, now):
        request = key.removeprefix("worker_start:")
        host = saved.get("host")
        try:
            with host_lock(f"launch-{request}", blocking=False):
                if accounts.check_state(key)["result"] != saved:
                    continue
                if saved.get("prepare_base") is not True:
                    if saved.get("operation") or host in down or host not in orcas:
                        continue
                    # An absent request may have been pruned after a successful start.
                    kind, found = read_request(orcas[host], request, saved)
                    if kind == "accepted" and all(isinstance(found[k], str) and found[k].strip()
                                                  for k in ("dispatch", "terminal")):
                        accounts.reservations(seats.note_dispatch, key, found["dispatch"], host=host,
                                              terminal=found["terminal"], pane=found["pane"],
                                              execution_host=found["execution_host"] or saved.get("execution_host"))
                    if kind != "unissued":
                        continue
                accounts.reservations(seats.expire_start, key, now)
        except (OSError, OrcaError, AttributeError, TypeError, KeyError):
            continue
