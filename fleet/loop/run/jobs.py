import re
from contextvars import ContextVar
from threading import Lock, Thread
from time import monotonic, time

from fleet.loop.run.log import action_line, failure_message, safe_job_message

CARD_RETRY = ContextVar("card_retry", default=False)
RETRY_DELAYS = (60, 120, 240, 480)
RETRY_EVERY = 15 * 60


def retry_delay(failures):
    return RETRY_DELAYS[failures - 1] if failures <= len(RETRY_DELAYS) else RETRY_EVERY


def card_job(key):
    return isinstance(key, tuple) and len(key) > 1 and key[1] in ("board", "card")


class Jobs:
    def __init__(self, clock=monotonic, *, wall_clock=time):
        self._wall_clock = wall_clock
        self._clock = clock
        self._lock = Lock()
        self._jobs = {}
        self._threads = []
        self._results = []
        self._backoffs = {}
        self._cards_after = 0

    def submit(self, key, work, *, report=None, retry=False, backoff=None, log=print):
        with self._lock:
            job = self._jobs.get(key)
            if job and job["running"]:
                return False
            if job and self._clock() < job["retry_at"]:
                if backoff is not None:
                    self._backoffs[key] = job["backoff"]
                return False
            if card_job(key) and self._clock() < self._cards_after:
                return False
            if job is None:
                job = self._jobs[key] = {"failures": 0, "retry_at": 0, "error": None}
            job["running"] = True
            thread = Thread(target=self._run, args=(key, work, report, retry, backoff, log), daemon=True)
            job["thread"] = thread
            self._threads = [alive for alive in self._threads if alive.is_alive()] + [thread]
        thread.start()
        return True

    def publish(self, record):
        with self._lock:
            self._results.append(record)

    def take_results(self):
        with self._lock:
            results, self._results = self._results, []
            results.extend(row for key, row in self._backoffs.items()
                           if key in self._jobs and self._clock() < self._jobs[key]["retry_at"])
            self._backoffs.clear()
            return results

    def state(self, key):
        with self._lock:
            job = self._jobs.get(key)
            if job and job["running"]:
                return "running"
            if card_job(key) and self._clock() < self._cards_after:
                return "waiting"
            if job is None:
                return "idle"
            return "waiting" if self._clock() < job["retry_at"] else "idle"

    def error(self, key):
        with self._lock:
            return self._jobs.get(key, {}).get("error")

    def wait(self, timeout):
        with self._lock:
            threads = list(self._threads)
        for thread in threads:
            thread.join(timeout)

    def join(self, key, timeout):
        with self._lock:
            job = self._jobs.get(key)
            thread = job.get("thread") if job else None
        if thread is not None:
            thread.join(timeout)

    def _run(self, key, work, report, retry, backoff, log):
        if card_job(key):
            CARD_RETRY.set(bool(self._jobs[key]["failures"]))
        try:
            result = work()
        except Exception as error:
            error_class = type(error).__name__
            message = failure_message(error)
            reason = f"{error_class}: {message}"
            if report is not None:
                report = {**report, "error_class": error_class}
            if report is None or retry:
                failure = None
                with self._lock:
                    job = self._jobs[key]
                    job["failures"] += 1
                    delay = retry_delay(job["failures"])
                    if card_job(key) and re.search(r"polling budget reached|rate limit|HTTP Error 429", message, re.I):
                        retry_at = re.search(r"retry_at=([0-9]+(?:\.[0-9]+)?)", message)
                        if retry_at:
                            delay = max(delay, float(retry_at[1]) - self._wall_clock())
                        self._cards_after = max(self._cards_after, self._clock() + delay)
                    job["retry_at"] = self._clock() + delay
                    job["error"] = reason
                    job["running"] = False
                    if backoff is not None:
                        diagnostic = f"{error_class}: {safe_job_message(message)}"
                        row = {**backoff, "error_class": error_class}
                        job["backoff"] = {**row, "state": f"waiting: {diagnostic}", "retry_at": self._wall_clock() + delay}
                        self._backoffs[key] = job["backoff"]
                        logged = job.setdefault("logged", set())
                        if diagnostic not in logged:
                            logged.add(diagnostic)
                            failure = {**row, "state": f"failed: {reason}"}
                    elif report is not None:
                        if report.get("kind") == "verdict stop" and "attempt" in report:
                            report["attempt"] += job["failures"] - 1
                        self._results.append({**report, "state": f"failed: {reason}"})
                if failure is not None:
                    log(action_line(failure))
                return
            result = f"failed: {reason}"
        with self._lock:
            del self._jobs[key]
            if report is not None and result is not None:
                self._results.append({**report, "state": result})
