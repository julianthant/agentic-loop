"""Runs the fleet loop: a check every minute or on request, each action as a background job."""

import secrets
from functools import partial
from threading import Lock
from time import time

from fleet.accounts.pick import SeatPick, extra_sessions, pick_seat
from fleet.accounts.usage import check_if_due
from fleet.github.checkout import fast_forward
from fleet.loop.decide import decide
from fleet.loop.mail import check_mail
from fleet.loop.run import actions
from fleet.loop.run.actions import Project, Seat
from fleet.loop.run.inputs import TrackingError, read_ticket, unknown_tier
from fleet.loop.run.jobs import Jobs
from fleet.store import DecisionsStore, Lease, LeaseSession, StoreError, open_project

INTERVAL = 60
POLL = 1

__all__ = ["INTERVAL", "Loop", "Project"]


class Loop:
    def __init__(self, projects, tracking, orcas, accounts, machine, *, run, paused=False, clock=time, jobs=None, log=print, pull=fast_forward):
        """orcas maps each host name to its Orca adapter; accounts is the machine's AccountsStore."""
        self.local_host = machine["accounts"].get("local_host", "local")
        self.projects = list(projects)
        self.tracking = tracking
        self.orcas = dict(orcas)
        self.accounts = accounts
        self.machine = machine
        self.run_id = run
        self.paused = paused
        self.clock = clock
        self.jobs = jobs or Jobs()
        self.log = log
        self.pull = pull
        self._pulls = {}  # repository to what its last main-checkout pull did
        self.hosts_down = set()
        self._hosts_lock = Lock()
        self.next_check_at = 0
        self._tried_request = 0
        self._in_flight = {}  # job key to the seat its start or restart takes
        self._moves = {}  # dispatch of a session told to hand off to whether a seat was free at the last check
        self._last_calls = set()  # dispatches of kept sessions told to write their handoff at 98%

    def run(self, stop, poll=POLL):
        """Check every INTERVAL seconds, or at once when a force check is pending, until stop is set."""
        while not stop.is_set():
            try:
                request = self.accounts.check_state("loop")
                pending = request["request_id"] if request["pending"] else 0
                # A forced check runs once at once; if it fails, the next timed check answers it.
                if pending and pending != self._tried_request or self.clock() >= self.next_check_at:
                    self._tried_request = pending or self._tried_request
                    self.check(pending)
                accounts = self.accounts.check_state("accounts")
                if accounts["pending"]:
                    self.jobs.submit(("accounts",), partial(self._accounts_job, accounts))
            except Exception as error:  # the loop outlives any one check
                self.log(f"fleet loop: check failed: {type(error).__name__}: {error}")
                self.next_check_at = self.clock() + INTERVAL
            stop.wait(poll)

    def check(self, request_id=0):
        """Read, decide and hand each action to a job; record the check for the page and return it."""
        now = self.clock()
        self.next_check_at = now + INTERVAL
        for host, orca in self.orcas.items():
            self.jobs.submit(("ping", host), partial(self._ping, host, orca))
        self._check_accounts()
        if self.local_host in self.orcas:
            self.jobs.submit(("mail",), partial(check_mail, self.orcas[self.local_host],
                                                DecisionsStore(self.accounts.path), self.log))
        project_leases = {}
        for project in self.projects:
            try:
                with open_project(project.database) as store:
                    project_leases[project.repository] = store.list_leases()
            except StoreError as error:
                self.log(f"fleet loop: {project.repository}: {error}")
        seats = [lease for leases in project_leases.values() for lease in leases]
        # A start or restart still running holds its seat although its lease may not exist yet.
        self._in_flight = {key: seat for key, seat in self._in_flight.items() if self.jobs.state(key) != "idle"}
        seats += self._in_flight.values()
        accounts = self.accounts.list_accounts(now=now)
        over, extra, last = extra_sessions(accounts, [lease for leases in project_leases.values() for lease in leases],
                                     self.machine["limits"], now)
        moves = {(lease.repository, lease.issue, lease.role): reason for lease, reason in extra}
        last_calls = {(lease.repository, lease.issue, lease.role): reason for lease, reason in last}
        self._last_calls &= {lease.session.dispatch for lease, _ in last}
        live = {lease.session.dispatch: lease for leases in project_leases.values() for lease in leases}
        for dispatch in self._moves.keys() - {lease.session.dispatch for lease, _ in extra}:
            lease = live.get(dispatch)
            if lease is None:
                self._moves.pop(dispatch, None)  # in place: a move job may be writing to it
            elif lease.session.host not in self._down() and lease.session.host in self.orcas:
                # It no longer has to move but may be resting on the hand-off text; forget it once told.
                self.jobs.submit(("resume", dispatch), partial(self._resume, self.orcas[lease.session.host], lease))
        records = [record for project in self.projects if (record := self._pull_main(project))]
        for project in self.projects:
            if project.repository not in project_leases:
                continue
            try:
                rows = self.tracking.issues(project.repository)
            except TrackingError as error:
                self.log(f"fleet loop: {error}")
                continue
            records += self._check_project(project, rows, project_leases[project.repository], seats, accounts,
                                           moves, last_calls, now)
        with self._hosts_lock:
            down = sorted(self.hosts_down)
        result = {"checked_at": now, "next_check_at": self.next_check_at, "actions": records,
                  "hosts_down": down, "paused": self.paused,
                  "over_threshold": [{"agent": agent, "account": account, "reason": reason}
                                     for (agent, account), reason in sorted(over.items())]}
        if request_id:
            result["request_id"] = request_id
        self.accounts.record_check("loop", result)
        return result

    def _pull_main(self, project):
        """Fast-forward the project's main checkout on this host in a job; report a skip or failure."""
        def work():
            self._pulls[project.repository] = self.pull(project.root, project.base_branch)
        self._submit((project.repository, "pull"), work)
        state = self._pulls.get(project.repository, "")
        if not state.startswith(("skipped", "failed")):
            return None  # only a skip or failure is worth a row; a pull that worked changes nothing to act on
        return {"repository": project.repository, "issue": 0, "role": "loop", "kind": "pull", "state": state}

    def _check_project(self, project, rows, leases, seats, accounts, moves, last_calls, now):
        if self.paused:
            return []
        tickets, infos = {}, {}
        for row in rows:
            ticket, info = read_ticket(row, self.machine["tiers"])
            tickets[ticket.issue], infos[ticket.issue] = ticket, info
        leases_by_key = {(lease.issue, lease.role): lease for lease in leases}
        records = []
        for lease in leases:
            info = infos.get(lease.issue)
            if lease.role == "coder" and info and tickets[lease.issue].open and info.status == "Todo":
                key = (project.repository, "card", lease.issue, "coder", lease.restarts)
                work = partial(actions.write_lease_card, self.tracking, project, lease.issue, lease.session.route)
                records.append({"repository": project.repository, "issue": lease.issue, "role": "coder",
                                "kind": "card", "attempt": lease.restarts, "tier": lease.session.tier,
                                "state": self._submit(key, work)})
            if info and (reason := moves.get((lease.repository, lease.issue, lease.role))):
                records.append(self._move(project, lease, info, reason, seats, accounts, now))
            if info and (reason := last_calls.get((lease.repository, lease.issue, lease.role))):
                records.append(self._last_call(project, lease, reason))
        for action in decide(tickets.values(), leases, now, tuple(self.machine["tiers"])):
            lease = leases_by_key.get((action.issue, action.role))
            state = self._dispatch(project, action, infos[action.issue], lease, seats, accounts, now)
            records.append({"repository": project.repository, "issue": action.issue, "role": action.role,
                            "kind": action.kind, "attempt": action.attempt, "tier": action.tier, "state": state})
        return records

    def _dispatch(self, project, action, info, lease, seats, accounts, now):
        key = (project.repository, action.kind, action.issue, action.role, action.attempt)
        if action.needs_decision:
            return "needs a decision"
        if action.kind == "start" and (reason := unknown_tier(action.tier, self.machine["tiers"])):
            return f"waiting: {reason}"
        down = self._down()
        claim = actions.read_claim(info.agent) if action.kind == "start" else None
        host = lease.session.host if lease else None
        if claim:
            host = claim[1]
        if host and (host in down or host not in self.orcas or host not in project.hosts):
            return "skipped: host down" if action.kind == "prompt" else "waiting: host down"
        if (state := self.jobs.state(key)) != "idle":
            return state
        if action.kind == "prompt":
            return self._submit(key, partial(actions.prompt, self.orcas[host], project, action, lease))
        seat = actions.claimed_seat(info.agent, accounts, action.tier) if claim else None
        if claim and seat is None:
            return "needs a decision: the claimed account is no longer configured"
        if seat is None:
            free = [account for account in accounts
                    if account.key.host in project.hosts and account.key.host in self.orcas]
            pick = pick_seat(action.tier, info.kind, "coder", self.machine["tiers"], free, seats, now=now,
                             limits=self.machine["limits"], host=host)
            if pick.route is None:
                return "waiting: " + "; ".join(pick.wait_reasons)
            token = secrets.token_hex(6) if action.kind == "start" else ""
            seat = Seat(pick.account.host, pick.account.account, pick.route, action.tier, token)
        if seat.host in down:
            return "waiting: host down"
        # Count the seat at once so a second ticket in this check, or the next check while the job runs,
        # does not take it too.
        held = Lease(action.issue, "coder", project.repository, "Coding", None,
                     LeaseSession("pending", "pending", seat.host, seat.account, seat.route, seat.tier),
                     0, now, now, None, 0)
        seats.append(held)
        self._in_flight[key] = held
        orca = self.orcas[seat.host]
        if action.kind == "start":
            return self._submit(key, partial(actions.start, self.tracking, orca, self.accounts, project, info, seat, action,
                                             run=self.run_id, machine=self.machine))
        return self._submit(key, partial(actions.restart, orca, self.orcas[host], self.accounts, project, info, seat,
                                         action, lease, run=self.run_id, machine=self.machine,
                                         tracking_url=self.tracking.url if host != self.local_host else None))

    def _move(self, project, lease, info, reason, seats, accounts, now):
        """Tell a session on an account over its threshold to hand off; again once a seat frees after it rested."""
        record = {"repository": project.repository, "issue": lease.issue, "role": lease.role, "kind": "move",
                  "attempt": lease.restarts, "tier": lease.session.tier, "account": lease.session.account}
        host, dispatch = lease.session.host, lease.session.dispatch
        if host in self._down() or host not in self.orcas:
            return {**record, "state": "skipped: host down"}
        others = [seat for seat in seats
                  if (seat.repository, seat.issue, seat.role) != (lease.repository, lease.issue, lease.role)]
        coder = next((seat.session.route for seat in others
                      if (seat.repository, seat.issue, seat.role) == (lease.repository, lease.issue, "coder")), None)
        if lease.role == "reviewer" and coder is None:
            pick = SeatPick(wait_reasons=("no coder lease",))
        else:
            pick = pick_seat(lease.session.tier, info.kind, lease.role, self.machine["tiers"],
                             [account for account in accounts if account.key.host == host], others, now=now,
                             limits=self.machine["limits"], coder_route=coder)
        free = pick.route is not None
        state = f"moving: {reason}" if free else f"resting: {reason}; " + "; ".join(pick.wait_reasons)
        if dispatch in self._moves and not free:
            self._moves[dispatch] = False  # so the next free seat texts it again, whatever the last text said
        elif dispatch not in self._moves or (free and not self._moves[dispatch]):
            def tell():
                actions.tell_to_hand_off(self.orcas[host], lease, reason)
                self._moves[dispatch] = free
            self._submit((project.repository, "move", lease.issue, lease.role, dispatch), tell)
        return {**record, "state": state}

    def _resume(self, orca, lease):
        actions.tell_to_resume(orca, lease)
        self._moves.pop(lease.session.dispatch, None)

    def _last_call(self, project, lease, reason):
        """Ask the one session left on an account at 98% of a window to write its handoff, once."""
        host, dispatch = lease.session.host, lease.session.dispatch
        state = f"handoff due: {reason}"
        if host in self._down() or host not in self.orcas:
            state = "skipped: host down"
        elif dispatch not in self._last_calls:
            def tell():
                actions.tell_to_write_handoff(self.orcas[host], lease, reason)
                self._last_calls.add(dispatch)
            self._submit((project.repository, "last call", lease.issue, lease.role, dispatch), tell)
        return {"repository": project.repository, "issue": lease.issue, "role": lease.role, "kind": "last call",
                "attempt": lease.restarts, "tier": lease.session.tier, "account": lease.session.account,
                "state": state}

    def _submit(self, key, work):
        return "started" if self.jobs.submit(key, work) else self.jobs.state(key)

    def _down(self):
        with self._hosts_lock:
            return set(self.hosts_down)

    def _ping(self, host, orca):
        try:
            orca.ping()
        except Exception:
            with self._hosts_lock:
                newly = host not in self.hosts_down
                self.hosts_down.add(host)
            if newly:
                self.log(f"fleet loop: host {host} does not answer; skipping it")
            return  # no retry backoff: the next check pings again, so a recovered host is used at once
        with self._hosts_lock:
            back = host in self.hosts_down
            self.hosts_down.discard(host)
        if back:
            self.log(f"fleet loop: host {host} answers again")

    def _check_accounts(self):
        request = self.accounts.check_state("accounts")
        self.jobs.submit(("accounts",), partial(self._accounts_job, request))

    def _accounts_job(self, request):
        check_if_due(self.accounts, self.machine, force=request["pending"])
        if request["pending"]:
            self.accounts.record_check("accounts", {"checked_at": time(), "request_id": request["request_id"]})
