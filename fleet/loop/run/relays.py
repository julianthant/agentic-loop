from threading import Event, Lock, Thread
from time import monotonic

RELAY_WAIT = 1.0
_RUNNING, _LOCK = set(), Lock()


def _start(key, work):
    with _LOCK:
        if key in _RUNNING:
            return lambda timeout: False
        _RUNNING.add(key)
    done, results = Event(), []

    def run():
        try:
            results.append(work())
        finally:
            with _LOCK:
                _RUNNING.discard(key)
            done.set()

    Thread(target=run, daemon=True).start()
    return lambda timeout: done.wait(timeout) and bool(results and results[0])


def relay_each(scope, works, wait=RELAY_WAIT):
    finished = {asker: _start((scope, asker), work) for asker, work in works.items()}
    deadline = monotonic() + wait
    return {asker for asker, done in finished.items() if not done(max(0.0, deadline - monotonic()))}
