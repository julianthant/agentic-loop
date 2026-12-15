"""Keep confirmed board writes visible until a post-write read arrives."""

from threading import Lock
from weakref import WeakValueDictionary


class Cards:
    def __init__(self):
        self._lock = Lock()
        self._serial = WeakValueDictionary()
        self._pending = {}

    def lock_for(self, repo, number):
        with self._lock:
            return self._serial.setdefault((repo, number), Lock())

    def publish(self, repo, number, card, field, value, revision):
        with self._lock:
            pending = self._pending.setdefault((repo, number), {})
            pending[field] = (card, value, revision)
        return card | {field: value}

    def usable(self, repo, number, sample, details, revision, fresh):
        if details is None or sample["stale"] and not sample.get("restored"):
            return False
        if not revision or fresh:
            return not revision
        with self._lock:
            return any(needed == revision for _, _, needed in self._pending.get((repo, number), {}).values())

    def read(self, repo, number, card, revision, *, tracked):
        with self._lock:
            key = repo, number
            pending = self._pending.get(key, {})
            for field, (before, value, needed) in list(pending.items()):
                if not tracked or revision >= needed or (card is not None and before["id"] != card["id"]):
                    del pending[field]
                else:
                    card = (card or before) | {field: value}
            if not pending:
                self._pending.pop(key, None)
            return card
