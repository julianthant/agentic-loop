"""Runs the orca CLI and accepts only exit 0 with JSON whose ok is literally true."""

import json
import subprocess
from shlex import join
from uuid import NAMESPACE_URL, uuid5

from fleet.orca.custody import host_lock, remember_selection, restore_selection

PAGE_LIMIT = 100


def retry_id(key):
    """Orca takes only a UUID as a retry request; a UUID made from the key replays the first request."""
    return str(uuid5(NAMESPACE_URL, key))


class OrcaError(RuntimeError):
    """An orca command failed, timed out or answered with something other than ok: true."""

    def __init__(self, message, code=None):
        super().__init__(message)
        self.code = code


def run_command(argv, timeout):
    try:
        reply = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired as error:
        raise TimeoutError(f"timed out after {timeout} s") from error
    return reply.returncode, reply.stdout


class Orca:
    def __init__(self, runner=run_command, command="orca", environment=None, timeout=120):
        self.runner = runner
        self.command = command
        self.environment = environment
        self.timeout = timeout

    def call(self, *args, timeout=None):
        argv = [self.command, *args]
        remote = self.environment not in (None, "local")
        over_ssh = remote and args[0] == "account"
        if self.environment and args[0] != "account":
            environment = self.environment
            if remote and args[:2] == ("orchestration", "worker-start"):
                argv += ["--on", environment]
                environment = "local"
            elif remote and args[:2] == ("orchestration", "worker-stop"):
                environment = "local"
            argv += ["--environment", environment]
        argv.append("--json")
        if over_ssh:
            argv = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "--", self.environment, join(argv)]
        try:
            code, stdout = self.runner(argv, timeout or self.timeout)
        except OSError as error:
            raise OrcaError(f"{' '.join(args[:2])}: {error}") from error
        if over_ssh and code == 255:
            raise OrcaError("SSH could not reach the Orca account host")
        try:
            data = json.loads(stdout)
        except ValueError as error:
            raise OrcaError(f"{' '.join(args[:2])}: invalid JSON") from error
        if not isinstance(data, dict) or code != 0 or data.get("ok") is not True:
            error = data.get("error") if isinstance(data, dict) else None
            reason = error.get("code") if isinstance(error, dict) else None
            raise OrcaError(f"{' '.join(args[:2])} failed (exit {code}): {error}", reason)
        return data.get("result") or {}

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

    def _active_account(self, agent):
        listing = self.call("account", "list")
        return (listing.get(agent) or {}).get("activeAccountId")

    def _select_account(self, agent, account):
        self.call("account", "select", "--agent", agent, "--account", account)
        if self._active_account(agent) != account:
            raise OrcaError("Orca account selection did not match the requested account")

    def start_worker(self, *, worktree, agent, model, effort, brief, title, request,
                     run=None, account=None, before_start=None):
        """Orca replays the first start for a repeated request key instead of starting a second worker."""
        if not request:
            raise ValueError("a worker start needs a request key")
        if not run:
            raise OrcaError("a worker start needs a bound Fleet Run")
        if not account:
            raise OrcaError("a worker start needs an account on this Orca host")
        target = self.environment if self.environment not in (None, "local") else None
        lock_name = f"account-launch-{retry_id(target)}" if target else "account-launch"
        with host_lock(lock_name) as lock:
            restore_selection(lock, self._select_account)
            previous = self._active_account(agent)
            if not previous:
                raise OrcaError("Orca has no active account selection to restore")
            if previous != account:
                remember_selection(lock, agent, previous)
            try:
                if previous != account:
                    self._select_account(agent, account)
                if before_start is not None:
                    before_start()
                receipt = self.call(
                    "orchestration", "worker-start", "--spec", brief, "--worktree", f"path:{worktree}",
                    "--agent", agent, "--model", model, *(("--effort", effort) if effort else ()),
                    "--retry-request", retry_id(request), "--run", run, "--full",
                )
            finally:
                restore_selection(lock, self._select_account)
        terminals = [effect.get("id") for effect in receipt.get("effects") or []
                     if effect.get("kind") == "terminal" and effect.get("role") == "agent" and effect.get("id")]
        if not receipt.get("dispatchId") or len(terminals) != 1:
            raise OrcaError("worker-start receipt lacks a dispatch or its one agent terminal")
        self.rename_tab(terminals[0], title)
        return {"dispatch": receipt["dispatchId"], "terminal": terminals[0]}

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

    def stop_worker(self, dispatch):
        return self.call("orchestration", "worker-stop", "--dispatch", dispatch)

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
        handles = []

        def visit(node, in_tab):
            if isinstance(node, list):
                for item in node:
                    visit(item, in_tab)
            elif isinstance(node, dict):
                if in_tab and node.get("type") == "terminal" and node.get("handle"):
                    handles.append(node["handle"])
                for key, value in node.items():
                    if key == "tabs":
                        for tab in value if isinstance(value, list) else []:
                            visit(tab.get("panes"), tab.get("title") == title)
                    elif isinstance(value, (dict, list)):
                        visit(value, in_tab)

        visit(listing.get("visualLayouts") or [], False)
        return handles[0] if len(handles) == 1 else None

    def ping(self, timeout=10):
        """Raise OrcaError when this host's Orca does not answer within timeout seconds."""
        status = self.call("status", timeout=timeout)
        if self.environment not in (None, "local"):
            self.call("account", "list", timeout=timeout)
        return status

    def ensure_worktree(self, *, repo, branch, base, request):
        """Return the path of the worktree on branch, creating it once from base when none exists."""
        try:
            return self._ticket_worktree(branch)
        except OrcaError as error:
            if error.code != "selector_not_found":
                raise
        self.call("worktree", "create", "--repo", f"path:{repo}", "--name", branch, "--branch", branch,
                  "--base-branch", base, "--no-parent", "--setup", "skip", "--retry-request", retry_id(request))
        return self._ticket_worktree(branch)

    def _ticket_worktree(self, branch):
        worktree = self.call("worktree", "show", "--worktree", f"branch:{branch}").get("worktree") or {}
        if worktree.get("isMainWorktree") or not worktree.get("path"):
            raise OrcaError(f"branch {branch} has no ticket worktree")
        return worktree["path"]
