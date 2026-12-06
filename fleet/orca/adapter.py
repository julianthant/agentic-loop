"""Runs the orca CLI and accepts only exit 0 with JSON whose ok is literally true."""

import base64
import hashlib
import json
import subprocess
import zlib
from functools import partial
from pathlib import PurePosixPath, PureWindowsPath
from shlex import join
from time import monotonic, sleep
from uuid import NAMESPACE_URL, uuid4, uuid5

from fleet.orca.custody import host_lock, remember_selection, restore_selection
from fleet.orca.failure import TERMINAL_GONE, OrcaError, clean_failed_start, failure_text
from fleet.orca.launch import launch_agent, launched
from fleet.orca.layout import tab_terminal
from fleet.orca.profile import claude_account

PAGE_LIMIT = 100

_REMOTE_COMMAND = """import base64, hashlib, json, subprocess, sys, textwrap, zlib
argv = json.loads(base64.b64decode(sys.argv[2]))
try:
    result = subprocess.run(argv, capture_output=True, timeout=float(sys.argv[1]))
    code, data = result.returncode, result.stdout
except subprocess.TimeoutExpired:
    code, data = 124, b''
except OSError:
    code, data = 127, b''
nonce = sys.argv[3]
for chunk in textwrap.wrap(base64.b64encode(zlib.compress(data)).decode(), 48):
    print(nonce + ' ' + chunk)
print(nonce + ' END', code, hashlib.sha256(data).hexdigest())
"""


def retry_id(key):
    """Orca takes only a UUID as a retry request; a UUID made from the key replays the first request."""
    return str(uuid5(NAMESPACE_URL, key))


def run_command(argv, timeout):
    return run_orca(argv, timeout)[:2]


def run_orca(argv, timeout):
    try:
        reply = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired as error:
        raise TimeoutError(f"timed out after {timeout} s") from error
    return reply.returncode, reply.stdout, reply.stderr


def _read_receipt(lines, nonce):
    parts = [line.removeprefix(nonce + " ") for line in lines if line.startswith(nonce + " ")]
    if not parts or not parts[-1].startswith("END "):
        return None
    try:
        _, code, digest = parts.pop().split()
        raw = zlib.decompress(base64.b64decode("".join(parts), validate=True))
        if hashlib.sha256(raw).hexdigest() != digest:
            raise ValueError("digest mismatch")
        return int(code), raw.decode()
    except (ValueError, zlib.error) as error:
        raise OrcaError("paired Orca returned incomplete command output") from error


class Orca:
    def __init__(self, runner=run_orca, command="orca", environment=None, timeout=120, *, ssh_alias=None,
                 coordinator=None):
        self.runner = runner
        self.command = command
        self.environment = environment
        self.timeout = timeout
        self.ssh_alias = ssh_alias
        self.coordinator = coordinator

    def call(self, *args, timeout=None):
        argv = [self.command, *args]
        remote = self.environment not in (None, "local")
        remote_account = remote and args[0] == "account"
        over_ssh = remote_account and self.ssh_alias is not None
        if self.environment and args[0] != "account":
            environment = self.environment
            if remote and args[:2] == ("orchestration", "worker-start"):
                argv += ["--on", environment]
                environment = "local"
            elif remote and args[:2] == ("orchestration", "worker-stop"):
                environment = "local"
            argv += ["--environment", environment]
        argv.append("--json")
        timeout = timeout or self.timeout
        try:
            if remote_account and not over_ssh:
                code, stdout = self.terminal_output(argv, timeout)
                stderr = ""
            else:
                if over_ssh:
                    argv = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "--",
                            self.ssh_alias, join(argv)]
                code, stdout, *rest = self.runner(argv, timeout)
                stderr = rest[0] if rest else ""
        except OSError as error:
            raise OrcaError(f"{' '.join(args[:2])}: {error}") from error
        if over_ssh and code == 255:
            raise OrcaError("SSH could not reach the Orca account host")
        try:
            data = json.loads(stdout)
        except ValueError as error:
            raise OrcaError(f"{' '.join(args[:2])} failed (exit {code}): invalid JSON; "
                            f"{failure_text(None, stderr)}") from error
        if not isinstance(data, dict) or code != 0 or data.get("ok") is not True:
            envelope = data if isinstance(data, dict) else {}
            payload = envelope.get("result")
            receipt = envelope | payload if isinstance(payload, dict) else envelope
            error = envelope.get("error")
            reason = error.get("code") if isinstance(error, dict) else None
            detail = error.get("data") if isinstance(error, dict) else None
            retry = detail.get("requestId") if isinstance(detail, dict) and detail.get("retrySafe") else None
            failure = OrcaError(f"{' '.join(args[:2])} failed (exit {code}): {failure_text(receipt, stderr)}",
                                reason, retry)
            failure.receipt = receipt
            if args[:2] == ("orchestration", "worker-start") and retry is None:
                status = receipt.get("status") or receipt.get("state")
                failure.refused = status == "failed" or (
                    status is None and (envelope.get("ok") is False or receipt.get("failedStage"))
                    and reason not in {"runtime_timeout", "start_outcome_unknown"}
                )
            raise failure
        return data.get("result") or {}

    def terminal_output(self, argv, timeout):
        """Run argv in a plain terminal this Orca opens and closes; return its exit code and standard output."""
        deadline = monotonic() + timeout

        def remaining():
            seconds = deadline - monotonic()
            if seconds <= 0:
                raise OrcaError("paired Orca returned no complete command receipt before timeout")
            return seconds

        repos = self.call("repo", "list", timeout=remaining()).get("repos") or []
        checkout = next((repo["path"] for repo in repos if repo.get("path")), None)
        if not checkout:
            raise OrcaError("paired Orca needs a registered checkout to run a command")
        nonce = uuid4().hex
        payload = base64.b64encode(json.dumps(argv).encode()).decode()
        # Orca pastes the command into the shell, so the entire program must be one physical line.
        command = join(["python3", "-c", "exec(" + repr(_REMOTE_COMMAND) + ")", str(remaining()), payload, nonce])
        result = self.call("terminal", "create", "--worktree", f"path:{checkout}", "--title", "Fleet transport",
                           "--command", command, timeout=remaining())
        handle = (result.get("terminal") or {}).get("handle")
        if not handle:
            raise OrcaError("paired Orca terminal create receipt lacks a handle")
        try:
            while True:
                result = self.call("terminal", "read", "--terminal", handle, "--limit", "5000", timeout=remaining())
                if (receipt := _read_receipt((result.get("terminal") or {}).get("tail") or [], nonce)) is not None:
                    return receipt
                sleep(min(0.2, remaining()))
        finally:
            self.call("terminal", "close", "--terminal", handle, timeout=min(timeout, 5))

    def create_run(self, terminal, *, request):
        receipt = self.call("orchestration", "run-create", "--objective", "Fleet loop", "--from", terminal,
                            "--retry-request", retry_id(request), "--full")
        run = (receipt.get("run") or {}).get("id")
        if not run:
            raise OrcaError("run-create receipt lacks a Run ID")
        return run

    def use_run(self, run, terminal):
        receipt = self.call("orchestration", "run-use", "--id", run, "--from", terminal, "--full")
        binding = receipt.get("run") or {}
        if (binding.get("id"), binding.get("coordinator_handle")) != (run, terminal):
            raise OrcaError("run-use did not confirm the Fleet Run belongs to this terminal")

    def _active_account(self, agent, *, listing=None):
        if listing is None:
            listing = self.call("account", "list")
        entry = listing.get(agent) or {}
        # Antigravity launches with its selection, which may differ from or replace the active account.
        if entry.get("restoresSelectionAtLaunch") or not entry.get("activeAccountId"):
            return entry.get("selectedAccountId")
        return entry.get("activeAccountId")

    def _select_account(self, agent, account):
        self.call("account", "select", "--agent", agent, "--account", account)
        if self._active_account(agent) != account:
            raise OrcaError("Orca account selection did not match the requested account")

    def start_worker(self, *, worktree, agent, model, effort, brief, title, request,
                     run=None, account=None, before_start=None, reselect=False,
                     goal_first=False, operation=None, launch_host=None, note_host=None):
        """Start or replay a worker and return the account observed under the host lock."""
        if not request:
            raise ValueError("a worker start needs a request key")
        if not run:
            raise OrcaError("a worker start needs a bound Fleet Run")
        if not account:
            raise OrcaError("a worker start needs an account on this Orca host")
        target = self.environment if self.environment not in (None, "local") else None
        lock_name = f"account-launch-{retry_id(target)}" if target else "account-launch"
        if goal_first:
            start = partial(launch_agent, self, worktree, agent, model, effort, brief, request, operation,
                            host=launch_host, note_host=note_host)
        else:
            command = ("orchestration", "worker-start", "--spec", brief, "--worktree", f"path:{worktree}",
                       "--agent", agent, "--model", model, *(("--effort", effort) if effort else ()),
                       "--retry-request", retry_id(request), "--run", run,
                       *(("--from", self.coordinator) if self.coordinator else ()), "--full")
            start = partial(self._worker_start_receipt, agent, command)
        started = self._start_on_account(lock_name, agent, account, reselect, before_start, start)
        self.rename_tab(started["terminal"], title)
        return started

    def _start_on_account(self, lock_name, agent, account, reselect, before_start, start):
        with host_lock(lock_name) as lock:
            restore_selection(lock, self._select_account)
            listing = self.call("account", "list")
            system = account == "system" and agent not in listing
            previous = self._active_account(agent, listing=listing)
            if not system and not previous:
                raise OrcaError("Orca has no active account selection to restore")
            if not system and previous != account:
                remember_selection(lock, agent, previous)
            try:
                if not system and (previous != account or reselect):
                    try:
                        self._select_account(agent, account)
                    except OrcaError as error:
                        error.refused = True  # no worker exists yet: the next attempt takes a new request
                        raise
                if before_start is not None:
                    before_start()
                receipt = start()
                terminals = [effect.get("id") for effect in receipt.get("effects") or []
                             if effect.get("kind") == "terminal" and effect.get("role") == "agent" and effect.get("id")]
                if not receipt.get("dispatchId") or len(terminals) != 1:
                    raise OrcaError("worker-start receipt lacks a dispatch or its one agent terminal")
                terminal = terminals[0]
                try:
                    if system:
                        observed = "system"
                    elif agent == "claude":
                        observed = claude_account(self, terminal)
                    else:
                        observed = receipt.get("accountId") or self._active_account(agent)
                except (OrcaError, OSError):
                    observed = None
                return {"dispatch": receipt["dispatchId"], "terminal": terminal, "account": observed}
            finally:
                restore_selection(lock, self._select_account)

    def _worker_start_receipt(self, agent, command):
        codex = agent == "codex"
        if codex:
            # Leave time for Orca to report whether it is still waiting for sign-in.
            command += ("--timeout-ms", str(max(1, int(self.timeout * 1000))))
        try:
            return self.call(*command, timeout=self.timeout + 30 if codex else self.timeout)
        except OrcaError as error:
            clean_failed_start(self, error, codex=codex)
            raise

    def ask(self, terminal, question, run=None):
        """Ask the orchestrator. A session outside the Run has no Dispatch for ask, so it mails the loop's Run."""
        if run:
            return self.call("orchestration", "send", "--to", f"run:{run}", "--type", "question", "--from", terminal,
                             "--subject", question[:80], "--body", question)
        return self.call("orchestration", "ask", "--from", terminal, "--question", question)

    def send_text(self, terminal, text):
        return self.call("terminal", "send", "--terminal", terminal, "--text", text, "--enter")

    def list_workers(self, run):
        workers, cursor = [], None
        while True:
            page = self.call("orchestration", "worker-list", "--run", run, "--limit", str(PAGE_LIMIT),
                             *(("--cursor", cursor) if cursor else ()))
            workers += page.get("workers") or []
            cursor = page.get("nextCursor")
            if not cursor:
                return workers

    def stop_worker(self, dispatch, *, terminal=None):
        if launched(dispatch):  # no Dispatch to fence: closing its terminal ends the session
            self.close_terminal(terminal)
            return {}
        result = self.call("orchestration", "worker-stop", "--dispatch", dispatch)
        if terminal and result.get("processAction") != "closed_agent_terminal":
            self.close_terminal(terminal)
        return result

    def close_terminal(self, terminal):
        try:
            self.call("terminal", "close", "--terminal", terminal)
        except OrcaError as error:
            if error.code not in TERMINAL_GONE:
                raise

    def rename_tab(self, terminal, title):
        return self.call("terminal", "rename", "--terminal", terminal, "--title", title)

    def read_tail(self, terminal, lines=50):
        result = self.call("terminal", "read", "--terminal", terminal, "--screen", "--limit", str(lines))
        return (result.get("terminal") or {}).get("tail") or []

    def open_terminal(self, *, worktree, title, command):
        result = self.call("terminal", "create", "--worktree", f"path:{worktree}", "--title", title,
                           "--command", command)
        handle = (result.get("terminal") or {}).get("handle")
        if not handle:
            raise OrcaError("terminal create receipt lacks a handle")
        return handle

    def read_mail(self, *, request):
        """Take this tab's oldest unread batch from its bound Run; Orca marks the batch handled.

        A repeat with the same request key returns the same batch, so a read lost before it was used can be taken again.
        """
        return self.call("orchestration", "check", "--full", "--retry-request", retry_id(request)).get("messages") or []

    def send_mail(self, *, to, kind, subject, body, request):
        """Send once per request key; a repeat replays the first send. Return the message id."""
        receipt = self.call("orchestration", "send", "--to", to, "--type", kind, "--subject", subject,
                            "--body", body, "--retry-request", retry_id(request))
        if not receipt.get("messageId"):
            raise OrcaError("send receipt lacks a message id")
        return receipt["messageId"]

    def reply(self, message_id, body, *, request):
        """Answer a message once per request key; a repeat replays the first reply."""
        return self.call("orchestration", "reply", "--id", message_id, "--body", body,
                         "--retry-request", retry_id(request))

    def find_tab(self, title):
        """Return the terminal of the one tab with this title, or None.

        Tab titles live in the visual layouts; a terminal's own title is whatever its program last set.
        """
        listing = self.call("terminal", "list", "--limit", "1000", "--include-visual-layouts")
        if listing.get("truncated"):
            raise OrcaError("terminal list is truncated")
        return tab_terminal(listing.get("visualLayouts") or [], title)

    def ping(self, timeout=None):
        """Check the runtime and, on a remote host, its account command route."""
        remote = self.environment not in (None, "local")
        if timeout is None:
            timeout = 30 if remote and self.ssh_alias is None else 10
        status = self.call("status", timeout=timeout)
        if remote:
            self.call("account", "list", timeout=timeout)
        return status

    def ensure_worktree(self, *, repo, branch, base):
        """Return the path of the worktree on branch, creating it from base when none exists."""
        try:
            return self._ticket_worktree(branch)
        except OrcaError as error:
            if error.code != "selector_not_found":
                raise
        if (self.environment not in (None, "local")
                and not (PurePosixPath(repo).is_absolute() or PureWindowsPath(repo).is_absolute())):
            code, path = self.terminal_output(
                ["python3", "-c", "import sys; from pathlib import Path; print(Path.home() / sys.argv[1])", repo],
                self.timeout,
            )
            if code or not path:
                raise OrcaError("paired Orca could not resolve the checkout relative to the host's home")
            repo = path.rstrip("\r\n")
        create = ("worktree", "create", "--repo", f"path:{repo}", "--name", branch, "--branch", branch,
                  "--base-branch", base, "--no-parent", "--setup", "skip")
        try:
            self.call(*create)
        except OrcaError as error:
            # Orca replays only a request it issued: it names one when a create's outcome is unknown, and that
            # id joins the create or replays its result. A fresh create here could make a second worktree.
            if error.request is None:
                raise
            try:
                self.call(*create, "--retry-request", error.request)
            except OrcaError as again:
                if again.code != "retry_not_replayable":
                    raise
        # shortcut: a create this process timed out on leaves no id, so a rerun that still finds no worktree
        # creates afresh; keep Orca's id in the store if a slow host ever makes a second worktree.
        return self._ticket_worktree(branch)

    def _ticket_worktree(self, branch):
        worktree = self.call("worktree", "show", "--worktree", f"branch:{branch}").get("worktree") or {}
        if worktree.get("isMainWorktree") or not worktree.get("path"):
            raise OrcaError(f"branch {branch} has no ticket worktree")
        return worktree["path"]
