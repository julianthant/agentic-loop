from threading import Event, Lock, Thread
from time import monotonic

RELAY_WAIT = 1.0
_RUNNING, _LOCK = {}, Lock()


def start_relay(key, work):
    with _LOCK:
        if key in _RUNNING:
            return _result(*_RUNNING[key])
        done, results = _RUNNING[key] = Event(), []

    def run():
        try:
            results.append(work())
        finally:
            with _LOCK:
                del _RUNNING[key]
            done.set()

    Thread(target=run, daemon=True).start()
    return _result(done, results)


def _result(done, results):
    return lambda timeout: bool(results and results[0]) if done.wait(timeout) else None


def start_relays(scope, works):
    finished = {asker: start_relay((scope, asker), work) for asker, work in works.items()}

    def waiting(timeout):
        deadline = monotonic() + timeout
        return {asker for asker, done in finished.items() if not done(max(0.0, deadline - monotonic()))}

    return waiting


def relay_each(scope, works, wait=RELAY_WAIT):
    return start_relays(scope, works)(wait)
