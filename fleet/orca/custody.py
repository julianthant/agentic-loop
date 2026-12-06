"""Serialize launches per Orca host while its provider account selection is borrowed."""

import json
import os
from contextlib import contextmanager
from fcntl import LOCK_EX, LOCK_NB, flock
from pathlib import Path


@contextmanager
def host_lock(name, wait=True):
    """Hold the named lock; without wait, a lock another process holds raises BlockingIOError at once."""
    directory = Path.home() / ".local" / "state" / "agentic-loop"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(directory / f"{name}.lock", os.O_CREAT | os.O_RDWR, 0o600)
    with os.fdopen(fd, "r+", encoding="utf-8") as lock:
        flock(lock, LOCK_EX if wait else LOCK_EX | LOCK_NB)
        yield lock


def remember_selection(lock, agent, account):
    # Keep the previous selection recoverable if a launcher dies before restoring it.
    json.dump([agent, account], lock)
    lock.flush()
    os.fsync(lock.fileno())


def restore_selection(lock, select):
    lock.seek(0)
    if saved := lock.read():
        select(*json.loads(saved))
        lock.seek(0)
        lock.truncate()
        lock.flush()
        os.fsync(lock.fileno())
