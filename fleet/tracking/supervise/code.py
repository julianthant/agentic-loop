import os
import sys
from contextlib import contextmanager
from threading import Lock
from time import time

from fleet.github.checkout import git
from fleet.tracking.api import Tracking

LOOP_CODE = "loop_code"
STREAM_ROUTE = "/api/events"


def checkout_head(root):
    code, head = git(root, "rev-parse", "--verify", "HEAD")
    return head if code == 0 else None


def report(started, root):
    head = checkout_head(root)
    return {"started": started, "head": head, "stale": bool(started and head and started != head)}


def started_by_launchd():
    return os.getppid() == 1


def record_loop_start(accounts, root, started):
    accounts.record_check(LOOP_CODE, {"checked_at": time(), "commit": started, "root": str(root)})


class InFlight:
    """Counts requests being handled; the page's event stream stays open for hours and never counts."""

    def __init__(self):
        self._lock = Lock()
        self._count = 0

    @property
    def idle(self):
        with self._lock:
            return self._count == 0

    @contextmanager
    def request(self, target):
        counted = target != STREAM_ROUTE
        if counted:
            with self._lock:
                self._count += 1
        try:
            yield
        finally:
            if counted:
                with self._lock:
                    self._count -= 1

    def watch(self, server):
        flight, base = self, server.RequestHandlerClass

        class Counted(base):
            def do_GET(self):
                with flight.request(self.path):
                    super().do_GET()

            def do_POST(self):
                with flight.request(self.path):
                    super().do_POST()

        server.RequestHandlerClass = Counted


class CodeTracking(Tracking):
    """Tracking whose status and loop reads say whether their process runs older code than the checkout."""

    def __init__(self, *args, root, started, **kwargs):
        super().__init__(*args, **kwargs)
        self.code_root, self.code_started = root, started

    def status(self, **kwargs):
        code = report(self.code_started, self.code_root)
        return super().status(**kwargs) | {"code": code, "stale_code": code["stale"]}

    def check_state(self, kind):
        state = super().check_state(kind)
        if kind != "loop":
            return state
        record = (super().check_state(LOOP_CODE)["result"] or {})
        code = report(record.get("commit"), self.code_root)
        return state | {"code": code, "stale_code": code["stale"]}


def stale_loop_notice(root, started, log=print):
    stale = report(started, root)["stale"]
    if stale:
        log("fleet loop: the checkout moved past the commit this loop started from; restart the loop to run the new code")
    return stale


def exit_when_stale(root, started, flight, stop_server, *, launchd):
    """The supervisor step that stops a launchd-started serve once its code is stale and no request is running."""
    def step():
        if launchd and flight.idle and report(started, root)["stale"]:
            print("fleet serve: code changed under this process and it is idle; exiting for launchd to restart it",
                  file=sys.stderr)
            stop_server()
    return step
