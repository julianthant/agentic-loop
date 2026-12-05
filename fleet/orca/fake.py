"""An in-memory Orca with the adapter's methods, for other parts' tests."""

from fleet.orca.adapter import OrcaError


class FakeOrca:
    def __init__(self):
        self.calls = []
        self.workers = []
        self.titles = {}
        self.screens = {}
        self.starts = {}
        self.failures = set()
        self.worktrees = {}
        self.down = False

    def fail_next(self, method):
        self.failures.add(method)

    def record(self, method, **fields):
        self.calls.append((method, fields))
        if self.down:
            raise OrcaError(f"{method} failed: host did not answer")
        if method in self.failures:
            self.failures.discard(method)
            raise OrcaError(f"{method} failed")

    def start_worker(self, *, worktree, agent, model, effort, brief, title, request, run=None):
        self.record("start_worker", worktree=worktree, agent=agent, model=model, effort=effort,
                    brief=brief, title=title, request=request, run=run)
        if not request:
            raise ValueError("a worker start needs a request key")
        if request not in self.starts:
            number = len(self.workers) + 1
            started = {"dispatch": f"ctx_{number}", "terminal": f"term_{number}"}
            self.workers.append({"dispatchId": started["dispatch"], "terminal": started["terminal"],
                                 "run": run, "worktree": worktree, "agent": agent, "model": model,
                                 "effort": effort, "state": "ready"})
            self.titles[started["terminal"]] = title
            self.starts[request] = started
        return dict(self.starts[request])

    def send_text(self, terminal, text):
        self.record("send_text", terminal=terminal, text=text)
        return {}

    def list_workers(self, run):
        self.record("list_workers", run=run)
        return [dict(worker) for worker in self.workers if worker["run"] == run]

    def stop_worker(self, dispatch):
        self.record("stop_worker", dispatch=dispatch)
        for worker in self.workers:
            if worker["dispatchId"] == dispatch:
                worker["state"] = "stopped"
        return {}

    def rename_tab(self, terminal, title):
        self.record("rename_tab", terminal=terminal, title=title)
        self.titles[terminal] = title
        return {}

    def read_tail(self, terminal, lines=50):
        self.record("read_tail", terminal=terminal, lines=lines)
        return self.screens.get(terminal, [])[-lines:]

    def open_terminal(self, *, worktree, title, command):
        self.record("open_terminal", worktree=worktree, title=title, command=command)
        handle = f"term_plain_{len(self.titles) + 1}"
        self.titles[handle] = title
        return handle

    def ping(self, timeout=10):
        self.record("ping", timeout=timeout)
        return {}

    def ensure_worktree(self, *, repo, branch, base, request):
        self.record("ensure_worktree", repo=repo, branch=branch, base=base, request=request)
        return self.worktrees.setdefault(branch, f"{repo}-worktrees/{branch}")
