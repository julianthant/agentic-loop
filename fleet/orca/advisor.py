import json
from os import environ
from pathlib import Path

from fleet.orca.failure import TERMINAL_GONE, OrcaError
from fleet.store import open_project

ADVISOR_MARKER = ".fleet-advisor"


def git(path, *args):
    from fleet.orca.adapter import run_command

    code, output = run_command(["git", "-C", str(path), *args], 60)
    if code:
        raise OrcaError(f"git {args[0]} failed for the advisor checkout (exit {code})")
    return output.strip()


def prepare_checkout(coder, path, commit):
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        git(coder, "worktree", "add", "--detach", str(path), commit)
    if (not (path / ".git").is_file() or Path(git(path, "rev-parse", "--show-toplevel")) != path.resolve()
            or git(path, "rev-parse", "HEAD") != commit
            or git(path, "rev-parse", "--symbolic-full-name", "HEAD") != "HEAD"):
        raise OrcaError("the advisor checkout must be detached at the requested head")
    (path / ADVISOR_MARKER).touch()
    ticket = path.parent
    database = ticket.parent.parent / "project.sqlite3"
    if ticket.parent.name == "tickets" and ticket.name.isdecimal() and database.is_file():
        with open_project(database) as store:
            store.record_owned(int(ticket.name), "advisor", "", str(path))


def stop_advisor(orca, dispatch, terminal, *, owner=None, accounts=None):
    from fleet.loop.run.ownership import guarded_close

    try:
        guarded_close(orca, terminal, dispatch=dispatch, action="stop", owner=owner, accounts=accounts)
    except OrcaError as error:
        if error.code not in TERMINAL_GONE | {"dispatch_not_found", "dispatch_inactive"}:
            raise
        guarded_close(orca, terminal, dispatch=dispatch, owner=owner, accounts=accounts)


def remove_checkout(path):
    if not path.exists():
        return
    if not (path / ADVISOR_MARKER).is_file() or not (path / ".git").is_file():
        raise OrcaError("refusing to remove a checkout that is not marked for this advisor")
    git(path, "worktree", "remove", "--force", str(path))


def service_environment():
    routing = {"ORCA_CLI_COMMAND", "ORCA_USER_DATA_PATH"}
    return {key: value for key, value in environ.items() if not key.startswith("ORCA_") or key in routing}


def mail_message(receipt, to):
    if message := receipt.get("messageId"):
        return message
    error = OrcaError(f"send to {to} left no message: {receipt.get('next') or json.dumps(receipt)}")
    error.receipt = receipt
    raise error
