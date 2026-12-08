import json
import os
import sys
from contextlib import contextmanager
from pathlib import Path
from threading import Condition
from time import time

from fleet.github.checkout import git
from fleet.loop.run.advisor import receipted
from fleet.orca import OrcaError
from fleet.store.accounts import AccountsStoreError
from fleet.tracking.api import Tracking
from fleet.tracking.api.http import APIError, parse_target
from fleet.tracking.supervise import Supervisor

CODE_ROOT = Path(__file__).resolve().parents[3]
LOOP_CODE = "loop_code"
RETRY_FIRST = 30
RETRY_CAP = 600
WAKE_AFTER_ATTEMPTS = 4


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
        return status | {"code": code, "stale_code": code["stale"], "restart": self.restart}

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


def restart_record(accounts, target):
    return accounts.check_state(f"serve_restart:{target}")["result"]


def record_restart(accounts, target, outcome, *, error=None, attempts=0, woken=False, retry_at=None):
    record = {"checked_at": time(), "target": target, "outcome": outcome, "error": error,
              "attempts": attempts, "woken": woken, "retry_at": retry_at}
    return accounts.record_check(f"serve_restart:{target}", record)["result"]


class RestartReceipt:
    def __init__(self, accounts, target):
        self.accounts, self.target = accounts, target
        self.journal = accounts.path.with_name("serve-restart.json")
        self.record, self.synced = None, True

    def load(self):
        try:
            local = json.loads(self.journal.read_text())
            local = local if local["target"] == self.target else None
        except (OSError, ValueError, KeyError, TypeError):
            local = None
        try:
            stored = restart_record(self.accounts, self.target) if self.accounts.path.is_file() else None
        except AccountsStoreError as error:
            print(f"fleet serve: could not read the restart receipt: {error}", file=sys.stderr)
            self.record = local or {"checked_at": 0, "target": self.target, "outcome": "exiting", "error": None,
                                    "attempts": 0, "woken": False, "retry_at": None}
            self.synced = local is None
            return self.record
        if local and (stored is None or local["checked_at"] > stored["checked_at"]):
            self.record, self.synced = local, False
            self.sync()
        else:
            self.record = stored
        return self.record

    def save(self, **changes):
        self.record = self.record | changes | {"checked_at": time()}
        self.synced = False
        try:
            draft = self.journal.with_suffix(".tmp")
            draft.write_text(json.dumps(self.record))
            draft.replace(self.journal)
        except OSError as error:
            print(f"fleet serve: could not journal the restart receipt: {error}", file=sys.stderr)
        self.sync()
        return self.record

    def sync(self):
        if self.synced:
            return
        try:
            self.accounts.record_check(f"serve_restart:{self.target}", self.record)
            self.synced = True
        except AccountsStoreError as error:
            print(f"fleet serve: could not record the restart: {error}", file=sys.stderr)


def retry_delay(attempts):
    return min(RETRY_FIRST * 2 ** (attempts - 1), RETRY_CAP)


def failed_start(restart, error, *, permanent):
    cause = f": {error.__cause__}" if getattr(error, "__cause__", None) else ""
    attempts = restart.get("attempts", 0) + 1
    return {"outcome": "failed" if permanent else "retrying",
            "error": f"Fleet tracking failed to start: {error}{cause}", "attempts": attempts,
            "woken": restart.get("woken", False), "retry_at": None if permanent else time() + retry_delay(attempts)}


def wake_after_retries(orca, receipt):
    restart = receipt.record
    if restart["outcome"] != "retrying" or restart["woken"] or restart["attempts"] < WAKE_AFTER_ATTEMPTS:
        return
    request = f"fleet:serve:restart-wake:{receipt.target}"
    try:
        status = orca.mail_receipt(request, service=True)
        if not receipted(status):
            terminal = Supervisor(None, None, [], orca, worktree=None, loop_command=None).orchestrator()
            if status.get("state") != "absent" or terminal is None:
                return
            orca.send_mail(to=terminal, kind="handoff", subject="fleet serve cannot start", request=request,
                           service=True, body=f"fleet serve has failed {restart['attempts']} starts at "
                           f"{receipt.target} and keeps retrying; tracking and the loop are down. {restart['error']}")
    except OrcaError as error:
        print(f"fleet serve: the orchestrator wake is unconfirmed: {error}", file=sys.stderr)
        return
    receipt.save(woken=True)


def exit_when_stale(root, started, flight, stop_server, *, launchd, accounts):
    def remember(target):
        if restart_record(accounts, target) is not None:
            return False
        record_restart(accounts, target, "exiting")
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
