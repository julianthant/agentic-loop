import base64
import hashlib
import json
import subprocess
import zlib
from shlex import join
from time import monotonic, sleep
from uuid import NAMESPACE_URL, uuid4, uuid5

from fleet.github.checkout import git
from fleet.orca.advisor import mail_message, service_environment
from fleet.orca.codex_wrapper import require_codex_wrapper
from fleet.orca.custody import host_lock, remember_selection, restore_selection
from fleet.orca.failure import TERMINAL_GONE, OrcaError, failure_text, worker_settled, worker_start_receipt
from fleet.orca.launch import launch_agent, launched, worker_terminal
from fleet.orca.profile import claude_account
from fleet.orca.prune import checkout_path, prepared_checkout, ticket_worktree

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


def allocation_refusal(allocation):
    error = OrcaError(f"Orca allocated a different branch for {allocation['requested']}: "
                      f"requested {allocation['requested']}, allocated {allocation['allocated']}, "
                      f"local ref {allocation['local']}, remote ref {allocation['remote']}, "
                      f"request {allocation['request']}")
    error.refused = True
    error.allocation = allocation
    return error


def retry_id(key):
    return str(uuid5(NAMESPACE_URL, key))


def run_command(argv, timeout):
    return run_orca(argv, timeout)[:2]


def run_orca(argv, timeout, **options):
    try:
        reply = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False, **options)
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

    def call(self, *args, timeout=None, service=False, envelope=False):
        argv = [self.command, *args]
        remote = self.environment not in (None, "local")
        remote_account = remote and args[0] == "account"
        over_ssh = remote_account and self.ssh_alias is not None
        if (environment := self.environment or ("local" if service else None)) and args[0] != "account":
            if remote and not service and args[:2] == ("orchestration", "worker-start"):
                argv += ["--on", environment]
                environment = "local"
            elif remote and not service and args[0] == "orchestration" and args[1] in {"worker-stop", "worker-show", "request-show"}:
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
                options = {"env": service_environment()} if service and self.runner is run_orca else {}
                code, stdout, *rest = self.runner(argv, timeout, **options)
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
            if args[:2] == ("orchestration", "worker-start") and retry is None and reason != "request_mismatch":
                status = receipt.get("status") or receipt.get("state")
                failure.refused = status == "failed" or (
                    status is None and (envelope.get("ok") is False or receipt.get("failedStage"))
                    and reason not in TERMINAL_GONE | {"runtime_timeout", "start_outcome_unknown"}
                )
            raise failure
        result = data.get("result") or {}
        return (result, data.get("id")) if envelope else result

    def terminal_output(self, argv, timeout):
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
        command = join(["python3", "-c", "exec(" + repr(_REMOTE_COMMAND) + ")", str(remaining()), payload, nonce])
        result = self.call("terminal", "create", "--worktree", f"path:{checkout}", "--title", "Fleet transport",
                           "--command", command, timeout=remaining())
        handle = (result.get("terminal") or {}).get("handle")
        if not handle:
            raise OrcaError("paired Orca terminal create receipt lacks a handle")
        try:
            while True:
                lines, page = [], {"limited": True, "nextCursor": "0"}
                while page.get("limited") and page.get("nextCursor") not in (None, page.get("latestCursor")):
                    page = self.call("terminal", "read", "--terminal", handle, "--cursor", page["nextCursor"],
                                     "--limit", "5000", timeout=remaining()).get("terminal") or {}
                    lines += page.get("tail") or []
                if (receipt := _read_receipt(lines, nonce)) is not None:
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
        if entry.get("restoresSelectionAtLaunch") or not entry.get("activeAccountId"):
            return entry.get("selectedAccountId")
        return entry.get("activeAccountId")

    def _select_account(self, agent, account):
        self.call("account", "select", "--agent", agent, "--account", account)
        if self._active_account(agent) != account:
            raise OrcaError("Orca account selection did not match the requested account")

    def start_worker(self, *, worktree, agent, model, effort, brief, title, request,
                     run=None, account=None, before_start=None, reselect=False,
                     goal_first=False, operation=None, launch_host=None, note_host=None, before_retry=None):
        if not request:
            raise ValueError("a worker start needs a request key")
        if not run:
            raise OrcaError("a worker start needs a bound Fleet Run")
        if not account:
            raise OrcaError("a worker start needs an account on this Orca host")
        if agent == "codex" and self.environment in (None, "local") and not self.ssh_alias:
            require_codex_wrapper()
        target = self.environment if self.environment not in (None, "local") else None
        lock_name = f"account-launch-{retry_id(target)}" if target else "account-launch"
        def start(path, prompt):
            nonlocal worktree
            worktree = path
            if goal_first:
                return launch_agent(self, path, agent, model, effort, prompt, request, operation,
                                    host=launch_host, note_host=note_host)
            command = ("orchestration", "worker-start", "--spec", prompt, "--worktree", f"path:{path}",
                       "--agent", agent, "--model", model, *(("--effort", effort) if effort else ()),
                       "--retry-request", retry_id(request), "--run", run,
                       *(("--from", self.coordinator) if self.coordinator else ()), "--full")
            return worker_start_receipt(self, agent, command, before_retry=before_retry)
        started = self._start_on_account(lock_name, agent, account, reselect, before_start,
                                         lambda prepared: start(*(prepared or (worktree, brief))))
        with worker_terminal(self, worktree, started) as terminal:
            self.rename_tab(terminal, title)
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
                        error.refused = True
                        raise
                receipt = start(before_start() if before_start is not None else None)
                terminals = [effect.get("id") for effect in receipt.get("effects") or []
                             if effect.get("kind") == "terminal" and effect.get("role") == "agent" and effect.get("id")]
                if not receipt.get("dispatchId") or len(terminals) != 1:
                    raise OrcaError("worker-start receipt lacks a dispatch or its one agent terminal", "pane_unconfirmed")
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
                return {"dispatch": receipt["dispatchId"], "terminal": terminal, "account": observed,
                        "pane": receipt.get("paneKey"), "execution_host": receipt.get("executionHostId")}
            finally:
                restore_selection(lock, self._select_account)

    def ask(self, terminal, question, run=None):
        if run:
            return self.call("orchestration", "send", "--to", f"run:{run}", "--type", "question", "--from", terminal,
                             "--subject", question[:80], "--body", question)
        return self.call("orchestration", "ask", "--from", terminal, "--question", question)

    def send_text(self, terminal, text):
        return self.call("terminal", "send", "--terminal", terminal, "--text", text, "--enter")

    def worker_state(self, dispatch, timeout=20, *, terminal=None):
        if launched(dispatch):
            try:
                result = self.call("terminal", "show", "--terminal", terminal, timeout=timeout)
            except OrcaError as error:
                if error.code not in TERMINAL_GONE:
                    raise
                result = {"terminal": {"connected": False}}
            connected = (result.get("terminal") or {}).get("connected")
            verdict = "live" if connected is True else "exited" if connected is False else "unknown"
            return result | {"projection": {"liveness": {"verdict": verdict}}}
        return self.call("orchestration", "worker-show", "--dispatch", dispatch, "--full", timeout=timeout)

    def bind_worker_environment(self, terminal, values):
        command = ["fleet", "lease", "bind", terminal, json.dumps(values)]
        status, _ = self.terminal_output(command, timeout=15)
        if status != 0:
            raise OrcaError("the worker host did not bind the Fleet lease environment")

    def interrupt(self, terminal):
        return self.call("terminal", "send", "--terminal", terminal, "--text", "\x1b")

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
        if launched(dispatch):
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
        return self.call("orchestration", "check", "--full", "--retry-request", retry_id(request)).get("messages") or []

    def send_mail(self, *, to, kind, subject, body, request, service=False):
        caller, options = (("--from", "Fleet"), {"service": True}) if service else ((), {})
        receipt = self.call("orchestration", "send", *caller, "--to", to, "--type", kind, "--subject", subject,
                            "--body", body, "--retry-request", retry_id(request), **options)
        return mail_message(receipt, to)

    def mail_receipt(self, request, *, service=False):
        options = {"service": True} if service else {}
        return self.call("orchestration", "request-show", "--request", retry_id(request), "--full", **options)

    def reply(self, message_id, body, *, request):
        return self.call("orchestration", "reply", "--id", message_id, "--body", body,
                         "--retry-request", retry_id(request))

    def terminal_alive(self, terminal):
        return not worker_settled(self, None, terminal=terminal)

    def show_terminal(self, terminal, *, timeout):
        return self.call("terminal", "show", "--terminal", terminal, timeout=timeout)

    def ping(self, timeout=None):
        remote = self.environment not in (None, "local")
        if timeout is None:
            timeout = 30 if remote and self.ssh_alias is None else 10
        status = self.call("status", timeout=timeout)
        if remote:
            self.call("account", "list", timeout=timeout)
        return status

    def ensure_worktree(self, *, repo, branch, base, on_create=None, on_receipt=None):
        repo = checkout_path(self, repo)
        try:
            return ticket_worktree(self, repo, branch)
        except OrcaError as error:
            if error.code != "selector_not_found":
                raise
        repo = prepared_checkout(self, repo)
        request = None
        create = ("worktree", "create", "--repo", f"path:{repo}", "--name", branch, "--branch", branch,
                  "--base-branch", base, "--no-parent", "--setup", "skip")
        try:
            created, request = self.call(*create, envelope=True)
        except OrcaError as error:
            if error.request is None:
                raise
            request = error.request
            try:
                created = self.call(*create, "--retry-request", error.request)
            except OrcaError as again:
                if again.code != "retry_not_replayable":
                    raise
                return ticket_worktree(self, repo, branch)
        if on_create and (worktree := created.get("worktree")) and (path := worktree.get("path")):
            on_create(path)
            actual = str(worktree.get("branch") or "").removeprefix("refs/heads/")
            if on_receipt:
                on_receipt(path, actual or branch, worktree.get("head"))
            if actual not in ("", branch):
                raise allocation_refusal({"requested": branch, "allocated": actual,
                                          **self.branch_refs(repo, branch), "request": request or "none"})
            return path
        return ticket_worktree(self, repo, branch)

    def branch_refs(self, repo, branch):
        found = {}
        for name, ref in (("local", f"refs/heads/{branch}"), ("remote", f"refs/remotes/origin/{branch}")):
            argv = ("rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
            try:
                if self.environment in (None, "local"):
                    code, output = git(repo, *argv)
                else:
                    code, output = self.terminal_output(["git", "-C", repo, *argv], self.timeout)
            except (OSError, TimeoutError, subprocess.SubprocessError, OrcaError):
                code, output = None, ""
            found[name] = "unknown" if code not in (0, 1) else output.strip() if code == 0 else "none"
        return found

    def remove_unlaunched_worktree(self, path):
        self.call("worktree", "rm", "--worktree", f"path:{path}", "--delete-branch")
