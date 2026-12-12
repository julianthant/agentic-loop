import json
from pathlib import Path

from fleet.loop.mail import send_leased_mail
from fleet.orca.adapter import OrcaError, retry_id
from fleet.orca.advisor import remove_checkout, stop_advisor
from fleet.orca.custody import host_lock
from fleet.store import LeaseSession, open_project
from fleet.store.diagnoses import read_diagnosis, release_diagnosis, reserve_diagnosis, settle_diagnosis

UNSENT = {"consumer_fenced", "dispatch_inactive", "terminal_not_found", "terminal_handle_stale"}


def advisor_lock(repo, number, *, blocking=True):
    return host_lock(f"advisor-{retry_id(f'{repo.casefold()}#{number}')}", blocking=blocking)


def receipted(status):
    receipt = status.get("receipt") or {}
    return bool((receipt.get("message") or {}).get("id") or receipt.get("messageId"))


def zero_recipients(receipt):
    count = (receipt or {}).get("recipients")
    return type(count) is int and count == 0


def relay_diagnosis(db, repo, issue, round_no, connect):
    def request(dispatch):
        return f"fleet:{repo.casefold()}#{issue}:diagnosis:{round_no}:{dispatch}:handoff"

    def write(change, *args):
        with open_project(db) as store:
            return change(store, issue, round_no, *args)

    adapters = {}

    def reach(host):
        if host not in adapters:
            if (orca := connect(host)) is None:
                raise OrcaError(f"host {host} is not configured")
            adapters[host] = orca
        return adapters[host]

    def target():
        with open_project(db) as store:
            row = read_diagnosis(store, issue, round_no)
            coder = next((lease.session for lease in store.list_leases()
                          if (lease.issue, lease.role) == (issue, "coder")), None)
        if row["delivered"]:
            return None
        if held := row["dispatch"]:
            if coder and (held, row["terminal"], row["host"]) == (coder.dispatch, coder.terminal, coder.host):
                return held, row["terminal"], row["host"]
            status = reach(row["host"]).mail_receipt(request(held), service=True)
            if receipted(status):
                write(settle_diagnosis, held)
                return None
            no_recipients = status.get("state") == "completed" and zero_recipients(status.get("receipt"))
            if status.get("state") != "absent" and not no_recipients:
                raise OrcaError(f"waiting for the diagnosis receipt for dispatch {held}")
            write(release_diagnosis, held)
        if coder:
            reach(coder.host)
            return write(reserve_diagnosis, (coder.dispatch, coder.terminal, coder.host))

    def send(dispatch, terminal, host):
        with open_project(db) as store:
            body = read_diagnosis(store, issue, round_no)["body"]
        try:
            # Orca 1.4.293 keeps a worker's unthreaded status to its creator as a passive note (app.asar, orchestration.send).
            reach(host).send_mail(to=terminal, kind="handoff", subject=f"Diagnosis: round {round_no} for #{issue}",
                                  body=body, request=request(dispatch), service=True)
        except OrcaError as error:
            if error.code in UNSENT or zero_recipients(error.receipt):
                write(release_diagnosis, dispatch)
            raise
        write(settle_diagnosis, dispatch)

    send_leased_mail(target, send, discard=lambda dispatch: write(release_diagnosis, dispatch))
    with open_project(db) as store:
        return bool(read_diagnosis(store, issue, round_no)["delivered"])


def advisor_paths(db, number):
    ticket = Path(db).absolute().parent / "tickets" / str(number)
    return ticket / "advisor", ticket / "advisor-start.json"


def read_pending(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None


def save_pending(path, state):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(state), encoding="utf-8")
    temp.replace(path)


def release_advisor(orca, db, number, advisor, *, mark, delete, accounts=None):
    checkout, pending_file = advisor_paths(db, number)
    pending = read_pending(pending_file) if advisor is None else None
    if not (advisor or pending):
        return False
    if advisor:
        session = advisor.session
        if advisor.stage != "Releasing":
            mark(advisor)
    else:
        if not pending.get("session"):
            raise OrcaError("advisor launch is unresolved; retry the original request before releasing it")
        session = LeaseSession(**pending["session"])
    stop_advisor(orca, session.dispatch, session.terminal, owner=(db, number, "advisor"), accounts=accounts)
    remove_checkout(checkout)
    pending_file.unlink(missing_ok=True)
    return delete(advisor) if advisor else True
