import json
from os import environ
from pathlib import Path
from time import time
from urllib.parse import urlsplit

from fleet.config.machine import config_dir
from fleet.orca.failure import OrcaError
from fleet.store import seats
from fleet.store.accounts import AccountsStore, AccountsStoreError

REQUIRED = {"FLEET_REPO", "FLEET_ISSUE", "FLEET_ROLE", "FLEET_PROJECT", "FLEET_DISPATCH_ID", "FLEET_DB"}
OPTIONAL = {"FLEET_API_URL", "FLEET_RUN"}


def lease_environment(repo, issue, role, db, *, remote_worktree=None, tracking_url=None):
    project = Path(remote_worktree) if remote_worktree else Path(db).absolute().parent.parent
    values = {"FLEET_REPO": repo, "FLEET_ISSUE": str(issue), "FLEET_ROLE": role, "FLEET_PROJECT": str(project),
              "FLEET_DB": "" if remote_worktree else str(Path(db).absolute())}
    url = urlsplit(tracking_url or "")
    if (remote_worktree and url.scheme in ("http", "https") and not url.username and url.hostname
            and url.hostname not in ("localhost", "127.0.0.1", "::1")):
        values["FLEET_API_URL"] = tracking_url
    return values


def publish_environment(orca, accounts, session, values, *, run=None):
    values = values | {"FLEET_DISPATCH_ID": session.dispatch}
    if run:
        values["FLEET_RUN"] = run
    if values["FLEET_DB"]:
        write_environment(accounts, session.terminal, values)
        return
    orca.bind_worker_environment(session.terminal, values)


def withdraw_environment(orca, accounts, terminal, dispatch, *, remote):
    if not remote:
        accounts.reservations(seats.withdraw_environment, terminal, dispatch)
        return
    code, _ = orca.terminal_output(["fleet", "lease", "unbind", terminal, dispatch], timeout=15)
    if code:
        raise OrcaError("the worker host did not withdraw the Fleet lease environment")


def read_published(orca, accounts, terminal, *, remote, key, dispatch):
    if not remote:
        return accounts.read_worker_environment(terminal)
    command = ["fleet", "lease", "show", terminal, "--probe", key, dispatch]
    code, output = orca.terminal_output(command, timeout=15)
    if code:
        raise OrcaError("the worker host did not show the Fleet lease environment")
    text = output.strip()
    if not text:
        return None
    record = json.loads(text)
    if record != {"dispatch": dispatch}:
        raise OrcaError("the worker host returned an unusable Fleet lease environment")
    return {"values": {"FLEET_DISPATCH_ID": dispatch}}


def write_environment(accounts, terminal, values):
    if (not terminal or not isinstance(values, dict) or not REQUIRED <= values.keys() <= REQUIRED | OPTIONAL
            or not all(isinstance(value, str) and "\x00" not in value for value in values.values())
            or not all(values[key] for key in REQUIRED - {"FLEET_DB"})):
        raise ValueError("invalid Fleet worker environment binding")
    accounts.record_check(f"worker_environment:{terminal}", {"checked_at": time(), "values": values})


def local_store():
    return AccountsStore(config_dir() / "accounts.sqlite3")


def export_environment(require_claim, *, receipt=False):
    terminal = environ.get("ORCA_TERMINAL_HANDLE")
    if not terminal:
        return
    accounts = local_store()
    if not accounts.path.is_file():
        return
    record = accounts.read_worker_environment(terminal)
    if record is not None:
        values = record["values"]
        try:
            require_claim(terminal, values)
        except AccountsStoreError:
            if receipt and values["FLEET_ROLE"] == "reviewer":
                return values
            raise
        if "FLEET_API_URL" in values:
            environ.setdefault("FLEET_API_URL", values["FLEET_API_URL"])
        environ.update({key: value for key, value in values.items() if key != "FLEET_API_URL"})
