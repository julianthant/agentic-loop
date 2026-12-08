import os
import sys
from contextlib import contextmanager
from pathlib import Path
from threading import Condition
from time import time

from fleet.github.checkout import git
from fleet.tracking.api import Tracking

CODE_ROOT = Path(__file__).resolve().parents[3]
LOOP_CODE = "loop_code"
STREAM_ROUTE = "/api/events"


def checkout_head(root):
    try:
        code, head = git(root, "rev-parse", "--verify", "HEAD")
    except Exception:
        return None
    return head if code == 0 else None


def report(started, root):
    head = checkout_head(root) if root is not None else None
    return {"started": started, "head": head, "stale": bool(started and head and started != head)}


def started_by_launchd():
    return os.getppid() == 1


def record_loop_start(accounts, root, started):
    accounts.record_check(LOOP_CODE, {"checked_at": time(), "commit": started, "root": str(root)})


class InFlight:
    def __init__(self):
        self._cond = Condition()
        self._count = 0
        self._refusing = 0
        self._closed = False

    @property
    def idle(self):
        with self._cond:
            return self._count == 0

    def close_if_idle(self):
        with self._cond:
            if self._count or self._closed:
                return self._closed
            self._closed = True
            return True

    def drain(self, timeout):
        with self._cond:
            return self._cond.wait_for(lambda: self._count == 0 and self._refusing == 0, timeout)

    @contextmanager
    def request(self, target):
        counted = target != STREAM_ROUTE
        with self._cond:
            admitted = not self._closed
            if not admitted:
                self._refusing += 1
            elif counted:
                self._count += 1
        try:
            yield admitted
        finally:
            with self._cond:
                if not admitted:
                    self._refusing -= 1
                elif counted:
                    self._count -= 1
                self._cond.notify_all()

    def watch(self, server):
        flight, base = self, server.RequestHandlerClass

        def refuse(handler):
            body = b'{"error": "restarting"}'
            handler.send_response(503)
            handler.send_header("Content-Type", "application/json")
            handler.send_header("Content-Length", str(len(body)))
            handler.send_header("Connection", "close")
            handler.end_headers()
            handler.wfile.write(body)
            handler.close_connection = True

        class Counted(base):
            def do_GET(self):
                with flight.request(self.path) as admitted:
                    super().do_GET() if admitted else refuse(self)

            def do_POST(self):
                with flight.request(self.path) as admitted:
                    super().do_POST() if admitted else refuse(self)

        server.RequestHandlerClass = Counted


class CodeTracking(Tracking):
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
        code = report(record.get("commit"), record.get("root"))
        return state | {"code": code, "stale_code": code["stale"]}


def stale_loop_notice(root, started, log=print):
    stale = report(started, root)["stale"]
    if stale:
        log("fleet loop: the checkout moved past the commit this loop started from; restart the loop to run the new code")
    return stale


def exit_when_stale(root, started, flight, stop_server, *, launchd):
    def step():
        if launchd and flight.idle and report(started, root)["stale"] and flight.close_if_idle():
            print("fleet serve: code changed under this process and it is idle; exiting for launchd to restart it",
                  file=sys.stderr)
            stop_server()
    return step
