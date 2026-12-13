
from fleet.orca.adapter import OrcaError, retry_id
from fleet.orca.launch import launch_dispatch


class FakeOrca:
    def __init__(self):
        self.calls = []
        self.workers = []
        self.titles = {}
        self.screens = {}
        self.starts = {}
        self.failures = []
        self.worktrees = {}
        self.linked_prs = {}
        self.checkouts = {}
        self.down = False
        self.terminal_replies = []
        self.inbox = []
        self.sent = {}
        self.woken = {}
        self.reads = {}
        self.ran_on = []
        self.harness = {}
        self.launch_receipts = {}
        self.request_receipts = {}

    def fail_next(self, method, *, code=None, request=None):
        self.failures.append((method, code, request))

    def record(self, method, **fields):
        self.calls.append((method, fields))
        if self.down:
            raise OrcaError(f"{method} failed: host did not answer")
        for index, (name, code, request) in enumerate(self.failures):
            if name == method:
                del self.failures[index]
                error = OrcaError(f"{method} failed", code, request)
                if (method == "start_worker" and request is None) or (method == "stop_worker" and code is None):
                    error.refused = True
                raise error

    def start_worker(self, *, worktree, agent, model, effort, brief, title, request,
                     run=None, account=None, before_start=None, reselect=False,
                     goal_first=False, operation=None, launch_host=None, note_host=None, before_retry=None,
                     hold_replacement=None):
        self.record("start_worker", worktree=worktree, agent=agent, model=model, effort=effort,
                    brief=brief, title=title, request=request, run=run, account=account, goal_first=goal_first,
                    operation=operation, launch_host=launch_host,
                    **({"reselect": True} if reselect else {}))
        entry = self.calls[-1]
        _, call = entry
        if not request:
            raise ValueError("a worker start needs a request key")
        if not run:
            raise OrcaError("a worker start needs a bound Fleet Run")
        if not account:
            raise OrcaError("a worker start needs an account on this Orca host")
        try:
            prepared = before_start() if before_start is not None else None
        except BaseException:
            del self.calls[next(index for index, made in enumerate(self.calls) if made is entry)]
            raise
        if prepared:
            worktree, brief = prepared
            call.update(worktree=worktree, brief=brief)
        if request not in self.starts:
            number = len(self.workers) + 1
            ran_on = self.ran_on.pop(0) if self.ran_on else account
            started = {"dispatch": launch_dispatch(request) if goal_first else f"ctx_{number}",
                       "terminal": f"term_{number}", "account": ran_on}
            self.workers.append({"dispatchId": started["dispatch"], "terminal": started["terminal"],
                                 "run": run, "account": account, "worktree": worktree, "agent": agent, "model": model,
                                 "effort": effort, "state": "ready"})
            self.titles[started["terminal"]] = title
            self.starts[request] = started
        return dict(self.starts[request])

    def send_text(self, terminal, text):
        self.record("send_text", terminal=terminal, text=text)
        return {}

    def worker_state(self, dispatch, timeout=20, *, terminal=None):
        self.record("worker_state", dispatch=dispatch)
        if dispatch not in self.harness:
            raise OrcaError("worker-show failed", "dispatch_not_found")
        return self.harness[dispatch]

    def bind_worker_environment(self, terminal, values):
        self.record("bind_worker_environment", terminal=terminal, values=values)

    def interrupt(self, dispatch, terminal, body):
        self.record("interrupt", dispatch=dispatch, terminal=terminal, body=body)
        return "m_interrupt"

    def list_workers(self, run):
        self.record("list_workers", run=run)
        return [dict(worker) for worker in self.workers if worker["run"] == run]

    def stop_target(self, dispatch, *, terminal):
        try:
            info = self.worker_state(dispatch, terminal=terminal)
        except OrcaError as error:
            if error.code != "dispatch_not_found":
                raise
            info = {}
        handle = next((w["terminal"] for w in self.workers if w["dispatchId"] == dispatch), terminal)
        return {"terminalResource": {"terminalHandle": handle}} | info

    def stop_worker(self, dispatch, *, terminal=None):
        self.record("stop_worker", dispatch=dispatch, **({"terminal": terminal} if terminal else {}))
        for worker in self.workers:
            if worker["dispatchId"] == dispatch:
                worker["state"] = "stopped"
        return {}

    def close_terminal(self, terminal):
        self.record("close_terminal", terminal=terminal)
        for worker in self.workers:
            if worker["terminal"] == terminal:
                worker["state"] = "stopped"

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

    def read_mail(self, *, request):
        self.record("read_mail", request=request)
        if request not in self.reads:
            self.reads[request], self.inbox = self.inbox, []
        return list(self.reads[request])

    def send_mail(self, *, to, kind, subject, body, request, service=False):
        self.record("send_mail", to=to, kind=kind, subject=subject, body=body, request=request)
        if kind == "handoff" and request not in self.sent:
            self.woken[request] = to
        return self.sent.setdefault(request, f"msg_sent_{len(self.sent) + 1}")

    def call(self, *args, **_kwargs):
        self.record("call", args=args)
        if args[:2] == ("orchestration", "request-show"):
            return self._request_show(args)
        if args[:2] == ("agent", "launch") and "--retry-launch" in args:
            operation = args[args.index("--retry-launch") + 1]
            if operation not in self.launch_receipts:
                terminal = f"term_{len(self.workers) + 1}"
                self.workers.append({"dispatchId": None, "terminal": terminal, "run": None, "state": "ready"})
                self.launch_receipts[operation] = {"outcome": {"kind": "terminal", "handle": terminal},
                                                   "prompt": {"outcome": "handed-to-terminal"}}
            return self.launch_receipts[operation]
        raise OrcaError(f"unexpected orca call: {' '.join(args[:2])}")

    def _request_show(self, args):
        request = args[args.index("--request") + 1]
        on = args[args.index("--on") + 1] if "--on" in args else None
        planted = self.request_receipts.get((on, request))
        if planted is not None:
            return planted
        if on is not None:
            return {"state": "absent"}
        return self._stored_receipt(request)

    def _stored_receipt(self, request):
        for key, message in self.sent.items():
            if request in (key, retry_id(key)):
                return {"state": "completed", "method": "orchestration.send", "receipt": {"messageId": message}}
        for key, batch in self.reads.items():
            if request in (key, retry_id(key)):
                return {"state": "completed", "method": "orchestration.check",
                        "receipt": {"messages": batch, "count": len(batch), "deliveryAcknowledged": True}}
        return {"state": "absent"}

    def mail_receipt(self, request, *, service=False):
        self.record("mail_receipt", request=request)
        if request in self.reads:
            batch = self.reads[request]
            return {"state": "completed", "method": "orchestration.check",
                    "receipt": {"messages": batch, "count": len(batch), "deliveryAcknowledged": True}}
        if request not in self.sent:
            return {"state": "absent"}
        return {"state": "completed", "method": "orchestration.send", "receipt": {"messageId": self.sent[request]}}

    def reply(self, message_id, body, *, request):
        self.record("reply", message_id=message_id, body=body, request=request)
        return {"messageId": self.sent.setdefault(request, f"msg_sent_{len(self.sent) + 1}")}

    def ping(self, timeout=10):
        self.record("ping", timeout=timeout)
        return {}

    def terminal_output(self, argv, timeout):
        self.record("terminal_output", argv=argv, timeout=timeout)
        return self.terminal_replies.pop(0)

    def terminal_alive(self, terminal):
        self.record("terminal_alive", terminal=terminal)
        return terminal in self.titles

    def show_terminal(self, terminal, *, timeout):
        self.record("show_terminal", terminal=terminal, timeout=timeout)
        if terminal not in self.titles:
            raise OrcaError("terminal not found", "terminal_not_found")
        return {"terminal": {"connected": self.terminal_alive(terminal)}}

    def ensure_worktree(self, *, repo, branch, base, issue, on_create=None, on_receipt=None):
        self.record("ensure_worktree", repo=repo, branch=branch, base=base, issue=issue)
        if branch not in self.worktrees:
            self.worktrees[branch] = f"{repo}-worktrees/{branch}"
            if on_create:
                on_create(self.worktrees[branch])
            if on_receipt:
                on_receipt(self.worktrees[branch], branch, None)
        return self.worktrees[branch]

    def link_pr(self, worktree, number):
        if self.linked_prs.get(worktree) != number:
            self.record("set_pr", worktree=worktree, number=number)
            self.linked_prs[worktree] = number

    def worktree_branch(self, path):
        return self.checkouts.get(path, next((branch for branch, current in self.worktrees.items() if current == path),
                                             None))

    def remove_unlaunched_worktree(self, path):
        self.record("remove_unlaunched_worktree", path=path)
        self.linked_prs.pop(path, None)
        self.worktrees = {branch: current for branch, current in self.worktrees.items() if current != path}
