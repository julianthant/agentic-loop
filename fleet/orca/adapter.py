"""Runs the orca CLI and accepts only exit 0 with JSON whose ok is literally true."""

import json
import subprocess

PAGE_LIMIT = 100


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
        if self.environment:
            argv += ["--environment", self.environment]
        argv.append("--json")
        try:
            code, stdout = self.runner(argv, timeout or self.timeout)
        except OSError as error:
            raise OrcaError(f"{' '.join(args[:2])}: {error}") from error
        try:
            data = json.loads(stdout)
        except ValueError as error:
            raise OrcaError(f"{' '.join(args[:2])}: invalid JSON") from error
        if not isinstance(data, dict) or code != 0 or data.get("ok") is not True:
            error = data.get("error") if isinstance(data, dict) else None
            reason = error.get("code") if isinstance(error, dict) else None
            raise OrcaError(f"{' '.join(args[:2])} failed (exit {code}): {error}", reason)
        return data.get("result") or {}

    def start_worker(self, *, worktree, agent, model, effort, brief, title, request, run=None):
        """Orca replays the first start for a repeated request key instead of starting a second worker."""
        if not request:
            raise ValueError("a worker start needs a request key")
        receipt = self.call(
            "orchestration", "worker-start", "--spec", brief, "--worktree", f"path:{worktree}",
            "--agent", agent, "--model", model, *(("--effort", effort) if effort else ()),
            "--retry-request", request, *(("--run", run) if run else ()), "--full",
        )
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

    def ping(self, timeout=10):
        """Raise OrcaError when this host's Orca does not answer within timeout seconds."""
        return self.call("status", timeout=timeout)

    def ensure_worktree(self, *, repo, branch, base, request):
        """Return the path of the worktree on branch, creating it once from base when none exists."""
        try:
            return self._ticket_worktree(branch)
        except OrcaError as error:
            if error.code != "selector_not_found":
                raise
        self.call("worktree", "create", "--repo", f"path:{repo}", "--name", branch, "--branch", branch,
                  "--base-branch", base, "--no-parent", "--setup", "skip", "--retry-request", request)
        return self._ticket_worktree(branch)

    def _ticket_worktree(self, branch):
        worktree = self.call("worktree", "show", "--worktree", f"branch:{branch}").get("worktree") or {}
        if worktree.get("isMainWorktree") or not worktree.get("path"):
            raise OrcaError(f"branch {branch} has no ticket worktree")
        return worktree["path"]
