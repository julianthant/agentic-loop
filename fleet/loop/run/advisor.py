import json
from pathlib import Path

from fleet.orca.adapter import OrcaError, retry_id
from fleet.orca.advisor import remove_checkout, stop_advisor
from fleet.orca.custody import host_lock
from fleet.store import LeaseSession, open_project


def advisor_lock(repo, number):
    return host_lock(f"advisor-{retry_id(f'{repo.casefold()}#{number}')}")


def keep_diagnosis(db, question, dispatch, text):
    if not db:
        return False
    with open_project(db) as store:
        return store.hold_answer(question, dispatch, text)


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


def release_advisor(orca, db, number, advisor, *, mark, delete):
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
    stop_advisor(orca, session.dispatch, session.terminal)
    remove_checkout(checkout)
    pending_file.unlink(missing_ok=True)
    return delete(advisor) if advisor else True
