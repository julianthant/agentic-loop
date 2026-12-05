"""Runs each action in its own background thread so a slow one never holds up a check."""

from threading import Lock, Thread
from time import monotonic

RETRY_DELAYS = (60, 120, 240, 480)
RETRY_EVERY = 15 * 60


def retry_delay(failures):
    return RETRY_DELAYS[failures - 1] if failures <= len(RETRY_DELAYS) else RETRY_EVERY


class Jobs:
    """A key runs once at a time; after a failure it waits 1, 2, 4, 8 and then every 15 minutes."""

    def __init__(self, clock=monotonic):
        self._clock = clock
        self._lock = Lock()
        self._jobs = {}
        self._threads = []

    def submit(self, key, work):
        """Start work under key unless that key is running or waiting to retry; return whether it started."""
        with self._lock:
            job = self._jobs.setdefault(key, {"running": False, "failures": 0, "retry_at": 0, "error": None})
            if job["running"] or self._clock() < job["retry_at"]:
                return False
            job["running"] = True
            thread = Thread(target=self._run, args=(key, work), daemon=True)
            self._threads = [alive for alive in self._threads if alive.is_alive()] + [thread]
        thread.start()
        return True

    def state(self, key):
        """Return running, waiting (to retry) or idle."""
        with self._lock:
            job = self._jobs.get(key)
            if job is None:
                return "idle"
            if job["running"]:
                return "running"
            return "waiting" if self._clock() < job["retry_at"] else "idle"

    def wait(self, timeout):
        """Join the jobs started so far, for tests and shutdown."""
        with self._lock:
            threads = list(self._threads)
        for thread in threads:
            thread.join(timeout)

    def _run(self, key, work):
        try:
            work()
        except Exception as error:  # one ticket's failure must never stop the loop
            with self._lock:
                job = self._jobs[key]
                job["failures"] += 1
                job["retry_at"] = self._clock() + retry_delay(job["failures"])
                job["error"] = f"{type(error).__name__}: {error}"
                job["running"] = False
            return
        with self._lock:
            # A finished key may be needed again: a prompt repeats each time a lease grows old.
            del self._jobs[key]
