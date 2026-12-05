"""Runs the fleet loop: a check every minute or on request, each action as a background job."""

import secrets
from functools import partial
from threading import Lock
from time import time

from fleet.accounts.pick import pick_seat
from fleet.accounts.usage import check_if_due
from fleet.loop.decide import decide
from fleet.loop.mail import check_mail
from fleet.loop.run import actions
from fleet.loop.run.actions import Project, Seat
from fleet.loop.run.inputs import TrackingError, read_ticket
from fleet.loop.run.jobs import Jobs
from fleet.store import DecisionsStore, Lease, LeaseSession, StoreError, open_project

INTERVAL = 60
POLL = 1

__all__ = ["INTERVAL", "Loop", "Project"]


class Loop:
    def __init__(self, projects, tracking, orcas, accounts, machine, *, clock=time, jobs=None, log=print):
        """orcas maps each host name to its Orca adapter; accounts is the machine's AccountsStore."""
        self.local_host = machine["accounts"].get("local_host", "local")
        self.projects = list(projects)
        self.tracking = tracking
        self.orcas = dict(orcas)
        self.accounts = accounts
        self.machine = machine
        self.clock = clock
        self.jobs = jobs or Jobs()
        self.log = log
        self.hosts_down = set()
        self._hosts_lock = Lock()
        self.next_check_at = 0
        self._tried_request = 0
        self._in_flight = {}  # job key to the seat its start or restart takes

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
        if self.local_host in self.orcas:  # the loop's own tab owns the Run, so its mail is on the local host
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
        records = []
        for project in self.projects:
            if project.repository not in project_leases:
                continue
            try:
                rows = self.tracking.issues(project.repository)
            except TrackingError as error:
                self.log(f"fleet loop: {error}")
                continue
            records += self._check_project(project, rows, project_leases[project.repository], seats, accounts, now)
        with self._hosts_lock:
            down = sorted(self.hosts_down)
        result = {"checked_at": now, "next_check_at": self.next_check_at, "actions": records, "hosts_down": down}
        if request_id:
            result["request_id"] = request_id
        self.accounts.record_check("loop", result)
        return result

    def _check_project(self, project, rows, leases, seats, accounts, now):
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
        if self.jobs.state(key) != "idle":
            return self.jobs.state(key)
        down = self._down()
        if action.kind == "prompt":
            host = lease.session.host
            if host in down or host not in self.orcas:
                return "skipped: host down"
            return self._submit(key, partial(actions.prompt, self.orcas[host], project, action, lease))
        # shortcut: seats only on the local host, because the brief's database and progress paths are local;
        # seat remote hosts once lease update reaches the tracking API from them, and restart remote coders then.
        if action.kind == "restart" and lease.session.host != self.local_host:
            return f"needs a decision: the dead coder ran on {lease.session.host}; restart it there by hand"
        seat = self._claimed_seat(info, accounts, action.tier) if action.kind == "start" else None
        if seat is None:
            free = [account for account in accounts if account.key.host == self.local_host
                    and account.key.host in project.hosts and account.key.host in self.orcas
                    and account.key.host not in down]
            pick = pick_seat(action.tier, info.kind, "coder", self.machine["tiers"], free, seats, now=now,
                             limits=self.machine["limits"])
            if pick.route is None:
                return "waiting: " + "; ".join(pick.wait_reasons)
            claim = secrets.token_hex(6) if action.kind == "start" else ""
            seat = Seat(pick.account.host, pick.account.account, pick.route, action.tier, claim)
        if seat.host in down or seat.host not in self.orcas:
            return "skipped: host down"
        # Count the seat at once so a second ticket in this check, or the next check while the job runs,
        # does not take it too.
        held = Lease(action.issue, "coder", project.repository, "Coding", None,
                     LeaseSession("pending", "pending", seat.host, seat.account, seat.route, seat.tier),
                     0, now, now, None, 0)
        seats.append(held)
        self._in_flight[key] = held
        orca = self.orcas[seat.host]
        if action.kind == "start":
            return self._submit(key, partial(actions.start, self.tracking, orca, project, info, seat, action))
        old = lease.session.host
        old_orca = None if old in down else self.orcas.get(old)
        return self._submit(key, partial(actions.restart, orca, old_orca, self.accounts, project, info, seat,
                                         action, lease))

    def _claimed_seat(self, info, accounts, tier):
        """The seat an earlier, unfinished start of this ticket claimed, so a rerun records the worker's seat."""
        claim = actions.read_claim(info.agent)
        if claim is None:
            return None
        token, host, route, tag = claim
        for account in accounts:
            if (account.key.host, account.key.agent) == (host, route.split("/")[0]) and \
                    actions.account_tag(account.key.account) == tag:
                return Seat(host, account.key.account, route, tier, token)
        return None  # the claimed account is gone from the configuration: claim again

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
