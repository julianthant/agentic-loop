import sqlite3
from pathlib import Path
from time import monotonic, sleep

BUSY_SECONDS = 30


def connect(path, *, read_only=False):
    if read_only:
        return sqlite3.connect(Path(path).absolute().as_uri() + "?mode=ro", uri=True, timeout=BUSY_SECONDS)
    connection = sqlite3.connect(path, timeout=BUSY_SECONDS)
    try:
        deadline = monotonic() + BUSY_SECONDS
        while True:
            try:
                mode = connection.execute("PRAGMA journal_mode = WAL").fetchone()[0]
                if mode not in ("wal", "memory"):
                    raise sqlite3.OperationalError("Could not enable WAL")
                break
            except sqlite3.OperationalError as error:
                if getattr(error, "sqlite_errorcode", None) != sqlite3.SQLITE_BUSY or monotonic() >= deadline:
                    raise
                sleep(0.01)
        return connection
    except BaseException:
        connection.close()
        raise
