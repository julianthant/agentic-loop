from threading import Event, Lock, Thread
from time import monotonic

RELAY_WAIT = 1.0
_RUNNING, _LOCK = {}, Lock()


def _start(key, work):
    with _LOCK:
        if key in _RUNNING:
            done, results = _RUNNING[key]
            return lambda timeout: done.wait(timeout) and bool(results and results[0])
        done, results = _RUNNING[key] = Event(), []

    def run():
        try:
            results.append(work())
        finally:
            with _LOCK:
                del _RUNNING[key]
            done.set()

    Thread(target=run, daemon=True).start()
    return lambda timeout: done.wait(timeout) and bool(results and results[0])


def start_relays(scope, works):
    finished = {asker: _start((scope, asker), work) for asker, work in works.items()}

    def waiting(timeout):
        deadline = monotonic() + timeout
        return {asker for asker, done in finished.items() if not done(max(0.0, deadline - monotonic()))}

    return waiting


def relay_each(scope, works, wait=RELAY_WAIT):
    return start_relays(scope, works)(wait)
