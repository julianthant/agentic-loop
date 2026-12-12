from threading import Lock, Thread
from time import monotonic, time

from fleet.loop.run.log import safe_job_message

RETRY_DELAYS = (60, 120, 240, 480)
RETRY_EVERY = 15 * 60


def retry_delay(failures):
    return RETRY_DELAYS[failures - 1] if failures <= len(RETRY_DELAYS) else RETRY_EVERY


class Jobs:
    def __init__(self, clock=monotonic, *, wall_clock=time):
        self._wall_clock = wall_clock
        self._clock = clock
        self._lock = Lock()
        self._jobs = {}
        self._threads = []
        self._results = []
        self._round_failures = []
        self._watched = set()

    def submit(self, key, work, *, report=None, retry=False, backoff=None):
        with self._lock:
            job = self._jobs.setdefault(key, {"running": False, "failures": 0, "retry_at": 0, "error": None})
            if backoff is not None:
                self._watched.add(key)
            if job["running"] or self._clock() < job["retry_at"]:
                return False
            job["running"] = True
            thread = Thread(target=self._run, args=(key, work, report, retry, backoff), daemon=True)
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
            return results

    def begin_round_watch(self, repository):
        with self._lock:
            self._watched = {key for key in self._watched if key[0] != repository}

    def take_round_reports(self):
        with self._lock:
            failures, self._round_failures = self._round_failures, []
            waiting = [job["backoff"] for key in self._watched
                       if (job := self._jobs.get(key)) and self._clock() < job["retry_at"]]
            return waiting, failures

    def state(self, key):
        with self._lock:
            job = self._jobs.get(key)
            if job is None:
                return "idle"
            if job["running"]:
                return "running"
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

    def _run(self, key, work, report, retry, backoff):
        try:
            result = work()
        except Exception as error:
            error_class = type(error).__name__
            message = str(error)
            reason = f"{error_class}: {message}"
            if report is not None:
                report = {**report, "error_class": error_class}
            if report is None or retry:
                with self._lock:
                    job = self._jobs[key]
                    job["failures"] += 1
                    delay = retry_delay(job["failures"])
                    job["retry_at"] = self._clock() + delay
                    job["error"] = reason
                    job["running"] = False
                    if backoff is not None:
                        reported = job.setdefault("reported", set())
                        job["backoff"] = {**backoff, "error_class": error_class,
                                          "state": f"waiting: {error_class}: {safe_job_message(message)}",
                                          "retry_at": self._wall_clock() + delay}
                        if reason not in reported:
                            reported.add(reason)
                            self._round_failures.append({**backoff, "error_class": error_class,
                                                         "state": f"failed: {reason}"})
                    elif report is not None:
                        self._results.append({**report, "state": f"failed: {reason}"})
                return
            result = f"failed: {reason}"
        with self._lock:
            del self._jobs[key]
            if report is not None and result is not None:
                self._results.append({**report, "state": result})
