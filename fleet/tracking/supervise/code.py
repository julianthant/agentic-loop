import os
import sys
from contextlib import contextmanager
from math import inf, nextafter
from pathlib import Path
from threading import Condition
from time import time

from fleet.github.checkout import git
from fleet.loop.run.advisor import UNSENT, receipted, zero_recipients
from fleet.orca import OrcaError
from fleet.store.accounts import AccountsStoreError
from fleet.tracking.api import Tracking
from fleet.tracking.api.http import APIError, parse_target
from fleet.tracking.supervise import orchestrator

CODE_ROOT = Path(__file__).resolve().parents[3]
LOOP_CODE = "loop_code"
LOOP_EXIT = "loop_exit"
RETRY_FIRST = 30
RETRY_CAP = 600
WAKE_AFTER_ATTEMPTS = 3
RESTART_DEFAULTS = {
    "error": None, "attempts": 0, "retry_at": None, "woken": False, "wake_round": 0, "wake_target": None,
}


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


def record_loop_exit(accounts, when, terminal):
    accounts.record_check(LOOP_EXIT, {"checked_at": when, "exited_at": when, "terminal": terminal, "reason": "code"})


def is_event_stream(method, target):
    if method != "GET":
        return False
    try:
        route, repo, params = parse_target(target)
    except APIError:
        return False
    return route == "events" and repo is None and not params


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

    def close_if_idle(self, before_close):
        with self._cond:
            if self._count or self._closed:
                return False
            if not before_close():
                return False
            self._closed = True
            return True

    def drain(self, timeout):
        with self._cond:
            return self._cond.wait_for(lambda: self._count == 0 and self._refusing == 0, timeout)

    @contextmanager
    def request(self, target, *, method="GET"):
        counted = not is_event_stream(method, target)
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
                with flight.request(self.path, method=self.command) as admitted:
                    super().do_GET() if admitted else refuse(self)

            def do_POST(self):
                with flight.request(self.path, method=self.command) as admitted:
                    super().do_POST() if admitted else refuse(self)

        server.RequestHandlerClass = Counted


class CodeTracking(Tracking):
    def __init__(self, *args, root, started, restart=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.code_root, self.code_started, self.restart = root, started, restart

    def status(self, **kwargs):
        code = report(self.code_started, self.code_root)
        status = super().status(**kwargs) if self.poller is not None else {"sources": {}}
        body = status | {"code": code, "stale_code": code["stale"], "restart": self.restart}
        failure = start_failure(self.accounts)
        return body if failure is None else body | {"loop_start": failure}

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
        log("fleet loop: the checkout moved past the commit this loop started from")
    return stale


def restart_record(accounts, target):
    stored = accounts.check_state(f"serve_restart:{target}")["result"]
    return None if stored is None else RESTART_DEFAULTS | stored


def record_restart(accounts, target, outcome, **fields):
    record = RESTART_DEFAULTS | {"checked_at": time(), "target": target, "outcome": outcome} | fields
    return accounts.record_check(f"serve_restart:{target}", record)["result"]


def update_restart(accounts, restart, **fields):
    record = restart | fields | {"checked_at": max(time(), restart["checked_at"] + 0.001)}
    return accounts.record_check(f"serve_restart:{restart['target']}", record)["result"]


def retry_delay(attempts):
    return min(RETRY_FIRST * 2 ** (attempts - 1), RETRY_CAP)


def wake_pending(restart):
    return bool(restart) and not restart["woken"] and restart["attempts"] >= WAKE_AFTER_ATTEMPTS


def wake_request(restart):
    return f"fleet:serve:restart-wake:{restart['wake_target'] or restart['target']}:{restart['wake_round']}"


def retry_waiting(restart, now):
    retry_at = None if restart is None else restart["retry_at"]
    return bool(restart and restart["outcome"] == "failed" and retry_at is not None and retry_at > now)


def started_fields(restart):
    if wake_pending(restart):
        return {"outcome": "started", "retry_at": None}
    return {"outcome": "started", "error": None, "attempts": 0, "retry_at": None, "woken": False,
            "wake_round": 0, "wake_target": None}


def failed_start(restart, error, *, now):
    cause = f": {error.__cause__}" if error.__cause__ else ""
    message = restart["error"] if wake_pending(restart) else f"Fleet tracking failed to start: {error}{cause}"
    attempts = restart["attempts"] + 1
    return restart | {"outcome": "failed", "error": message, "attempts": attempts,
                      "retry_at": now + retry_delay(attempts)}


def wake_after_failures(orca, accounts, restart):
    if not wake_pending(restart):
        return restart
    request = wake_request(restart)
    try:
        status = orca.mail_receipt(request, service=True)
        if not receipted(status):
            if status.get("state") == "completed" and zero_recipients(status.get("receipt")):
                return update_restart(accounts, restart, wake_round=restart["wake_round"] + 1)
            terminal = orchestrator(orca, accounts)
            if status.get("state") != "absent" or terminal is None:
                return restart
            orca.send_mail(to=terminal, kind="handoff", subject="fleet serve could not start", request=request,
                           service=True, body=f"fleet serve failed {restart['attempts']} starts at {restart['target']}; "
                           f"tracking and the loop are down and it keeps retrying. {restart['error']}")
    except OrcaError as error:
        if error.code in UNSENT or zero_recipients(error.receipt):
            return update_restart(accounts, restart, wake_round=restart["wake_round"] + 1)
        print(f"fleet serve: the orchestrator wake is unconfirmed: {error}", file=sys.stderr)
        return restart
    return update_restart(accounts, restart, woken=True)


def exit_when_stale(root, started, flight, stop_server, *, launchd, accounts):
    def remember(target):
        try:
            if restart_record(accounts, target) is not None:
                return False
            previous = restart_record(accounts, started) if started else None
        except AccountsStoreError:
            return False
        fields = {}
        if wake_pending(previous):
            fields = {"error": previous["error"], "attempts": previous["attempts"], "woken": False,
                      "wake_round": previous["wake_round"],
                      "wake_target": previous["wake_target"] or previous["target"]}
        record_restart(accounts, target, "exiting", **fields)
        return True

    def step():
        if not launchd or not flight.idle:
            return
        code = report(started, root)
        if code["stale"] and flight.close_if_idle(lambda: remember(code["head"])):
            print("fleet serve: code changed under this process and it is idle; exiting for launchd to restart it",
                  file=sys.stderr)
            stop_server()
    return step


def recorded_code(accounts):
    record = (accounts.check_state(LOOP_CODE)["result"] or {})
    root = record.get("root")
    if not root:
        return {"started": record.get("commit"), "head": None, "stale": False}
    return report(record.get("commit"), root)


def replacement_failure(accounts, now, startup_window, down_after):
    tab = accounts.check_state("loop_tab")["result"] or {}
    opened_at = tab.get("checked_at")
    if not tab.get("terminal") or opened_at is None:
        return None
    loop_at = (accounts.check_state("loop")["result"] or {}).get("checked_at")
    if loop_at is not None and now - loop_at <= down_after:
        return None
    if tab.get("outage") != (loop_at or 0):
        return None
    if loop_at is not None and loop_at > opened_at:
        return None
    if now - opened_at <= startup_window:
        return None
    code = recorded_code(accounts)
    if not code["head"]:
        return None
    if code["stale"]:
        return "the replacement loop is not running"
    started_at = (accounts.check_state(LOOP_CODE)["result"] or {}).get("checked_at")
    if started_at is not None and started_at > opened_at:
        return "the replacement loop is not running"
    return None


def note_failed_start(accounts, head, error, now):
    key = f"loop_start:{head}"
    current = accounts.check_state(key)["result"] or {}
    if current.get("outcome") == "failed":
        return current
    record = {"checked_at": now, "target": head, "outcome": "failed", "error": str(error), "woken": False}
    return accounts.record_check(key, record)["result"]


def wake_is_pending(failure):
    return bool(failure) and failure.get("outcome") == "failed" and not failure.get("woken")


def remember_start_wake(accounts, head):
    key = f"loop_start:{head}"
    current = accounts.check_state(key)["result"] or {}
    if not wake_is_pending(current):
        return
    later = nextafter(current["checked_at"], inf)
    accounts.record_check(key, current | {"woken": True, "checked_at": later})


def start_failure(accounts):
    if accounts is None:
        return None
    head = recorded_code(accounts)["head"]
    if not head:
        return None
    record = accounts.check_state(f"loop_start:{head}")["result"] or {}
    if record.get("outcome") != "failed" or not record.get("error") or record.get("target") != head:
        return None
    heard = (accounts.check_state("loop")["result"] or {}).get("checked_at")
    failed_at = record.get("checked_at")
    if heard is not None and failed_at is not None and heard > failed_at:
        return None
    return {"target": head, "outcome": "failed", "error": record["error"]}
