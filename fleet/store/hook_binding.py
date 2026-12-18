"""Whether this terminal has a Fleet lease binding, read with the standard library alone so the lease hook can skip Fleet."""

import os
import sqlite3
from contextlib import closing
from pathlib import Path

SESSION = ("FLEET_REPO", "FLEET_ISSUE", "FLEET_ROLE", "FLEET_DISPATCH_ID")


def unbound(environ=os.environ):
    terminal = environ.get("ORCA_TERMINAL_HANDLE")
    if not terminal:
        return True
    if all(environ.get(name) for name in SESSION):
        return False
    store = Path(environ.get("FLEET_CONFIG_DIR") or Path.home() / ".config" / "agentic-loop") / "accounts.sqlite3"
    if not store.is_file():
        return True
    try:
        with closing(sqlite3.connect(store.absolute().as_uri() + "?mode=ro", uri=True, timeout=1)) as connection:
            if not connection.execute("SELECT 1 FROM sqlite_master WHERE name = 'fleet_checks'").fetchone():
                return True
            row = connection.execute("SELECT result FROM fleet_checks WHERE kind = ?",
                                     (f"worker_environment:{terminal}",)).fetchone()
    except sqlite3.Error:
        return False
    return not (row and row[0])
