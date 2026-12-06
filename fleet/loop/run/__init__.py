"""Runs the fleet loop: a check every minute or on request, each action as a background job."""

import secrets
from functools import partial
from threading import Lock
from time import time

from fleet.accounts.pick import SeatPick, extra_sessions, pick_seat
from fleet.accounts.usage import check_accounts
from fleet.github.checkout import fast_forward
from fleet.loop.decide import DEAD_AGE, Action, decide, held_or_nonwork
from fleet.loop.mail import check_mail
from fleet.loop.run import actions
from fleet.loop.run.actions import Project, Seat
from fleet.loop.run.advisor import advisor_lock
from fleet.loop.run.inputs import TrackingError, read_ticket, unknown_tier
from fleet.loop.run.jobs import Jobs
from fleet.loop.run.release import release
from fleet.loop.work import sweep
from fleet.store import DecisionsStore, Lease, LeaseSession, StoreError, open_project

INTERVAL = 60
POLL = 1

__all__ = ["INTERVAL", "Loop", "Project"]


class Loop:
    def __init__(self, projects, tracking, orcas, accounts, machine, *, run, paused=False, clock=time, jobs=None, log=print,
                 read_usage=None, pull=fast_forward):
        """orcas maps each host name to its Orca adapter; accounts is the machine's AccountsStore.

        read_usage reads Orca's account usage into accounts once, at the start of every check."""
        self.read_usage = read_usage or partial(check_accounts, accounts, machine)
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
        self._pulls = {}  # repository to the pull outcomes no check has reported yet
        self._pulls_lock = Lock()
        self._taken = {}  # repository to how many pull outcomes the running check has put in its result
        self.hosts_down = set()
        self._hosts_lock = Lock()
        self.next_check_at = 0
        self._tried_request = 0
        self._sweeps = {}  # repository to the sweep results no check has reported yet
        self._released = []
        self._results_lock = Lock()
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
        self.read_usage()  # just in time: every pick in this check uses this one reading
        if self.local_host in self.orcas:
            self.jobs.submit(("mail",), partial(check_mail, self.orcas[self.local_host],
                                                DecisionsStore(self.accounts.path), self.log, on_sign_in=self._sign_in_mail))
        project_leases = {}
        for project in self.projects:
            try:
                with open_project(project.database) as store:
                    store.expire_test_slots(now - DEAD_AGE)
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
        with self._results_lock:
            records, self._released = self._released, []
        for project in self.projects:
            records.extend(self._pull_main(project))
        prepared = []
        for project in self.projects:
            if project.repository not in project_leases:
                continue
            try:
                prepared.append((project, self.tracking.issues(project.repository)))
            except TrackingError as error:
                self.log(f"fleet loop: {error}")
        # Workers stopped by a limit move first, so none waits behind new work for a seat.
        switching = {}
        for project, rows in prepared:
            switches = self._switch_limited(project, rows, project_leases[project.repository], seats, accounts, now)
            switching[project.repository] = {record["issue"] for record in switches}
            records += switches
        accounts = self.accounts.list_accounts(now=now)  # a limit seen on a screen is now held
        for project, rows in prepared:
            records += self._check_project(project, rows, project_leases[project.repository], seats, accounts,
                                           switching[project.repository], moves, last_calls, now)
        with self._hosts_lock:
            down = sorted(self.hosts_down)
        result = {"checked_at": now, "next_check_at": self.next_check_at, "actions": records,
                  "hosts_down": down, "paused": self.paused,
                  "over_threshold": [{"agent": agent, "account": account, "reason": reason}
                                     for (agent, account), reason in sorted(over.items())]}
        if request_id:
            result["request_id"] = request_id
        self.accounts.record_check("loop", result)
        with self._pulls_lock:
            for repository, count in self._taken.items():
                del self._pulls.get(repository, [])[:count]
        return result

    def _switch_limited(self, project, rows, leases, seats, accounts, now):
        """Restart each live coder whose account is at its limit, or whose screen shows the limit stop, elsewhere."""
        if self.paused:
            return []
        entries = {}
        for row in rows:
            ticket, info = read_ticket(row, self.machine["tiers"])
            entries[ticket.issue] = (ticket, info)
        records = []
        for lease in leases:
            ticket, info = entries.get(lease.issue, (None, None))
            session = lease.session
            if (lease.role != "coder" or ticket is None or not ticket.open or held_or_nonwork(ticket)
                    or session.host in self._down() or session.host not in self.orcas or session.host not in project.hosts):
                continue
            account = next((a for a in accounts if a.key == actions.account_key(session)), None)
            reason = actions.switch_reason(self.orcas[session.host], self.accounts, lease, account, now,
                                           dead=now - lease.updated_at >= DEAD_AGE)
            if reason:
                accounts[:] = self.accounts.list_accounts(now=now)
                records.append(self._switch(project, lease, info, reason, seats, accounts, now))
        return records

    def _switch(self, project, lease, info, reason, seats, accounts, now):
        session = lease.session
        action = Action("restart", lease.issue, "coder", lease.restarts + 1, session.tier)
        key = (project.repository, "restart", lease.issue, "coder", action.attempt)
        record = {"repository": project.repository, "issue": lease.issue, "role": "coder", "kind": "switch",
                  "attempt": action.attempt, "tier": session.tier, "account": session.account}
        if (state := self.jobs.state(key)) != "idle":
            return {**record, "state": state}
        if lease.stage == "Merging" and actions.pr_mid_merge(project.repository, info.branch):
            return {**record, "state": "waiting: mid-merge"}
        others = [seat for seat in seats if seat is not lease]
        # The worktree lives on the lease's host, so the new seat is on it too.
        free = [a for a in actions.seatable(accounts, self.machine) if a.key.host == session.host]
        pick = pick_seat(session.tier, info.kind, "coder", self.machine["tiers"], free, others, now=now,
                         limits=self.machine["limits"])
        if pick.route is None:
            return {**record, "state": f"waiting: {reason}; " + "; ".join(pick.wait_reasons)}
        seat = Seat(session.host, pick.account.account, pick.route, session.tier)
        held = Lease(lease.issue, "coder", project.repository, "Coding", None,
                     LeaseSession("pending", "pending", seat.host, seat.account, seat.route, seat.tier),
                     0, now, now, None, 0)
        seats[:] = [*others, held]
        self._in_flight[key] = held

        def switch():
            actions.record_switch(self.accounts, project, lease, reason, seat, now, local=session.host == self.local_host)
            actions.restart(self.orcas[session.host], self.orcas[session.host], self.accounts, project, info, seat,
                            action, lease, run=self.run_id, machine=self.machine,
                            tracking_url=self.tracking.url if session.host != self.local_host else None)
        return {**record, "state": self._submit(key, switch) + f": {reason}, to {seat.account}"}

    def _pull_main(self, project):
        """Fast-forward the project's main checkout in a job; report each skip or failure once."""
        with self._pulls_lock:
            done = list(self._pulls.get(project.repository, []))
        self._taken[project.repository] = len(done)  # dropped once the check is saved, so a failed save loses none

        def work():
            outcome = self.pull(project.root, project.base_branch)
            with self._pulls_lock:
                self._pulls.setdefault(project.repository, []).append(outcome)
        self._submit((project.repository, "pull"), work)
        return [{"repository": project.repository, "issue": 0, "role": "loop", "kind": "pull", "state": state}
                for state in done if state.startswith(("skipped", "failed"))]

    def _check_project(self, project, rows, leases, seats, accounts, switching, moves, last_calls, now):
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
            if lease.issue in switching or info and held_or_nonwork(tickets[lease.issue]):
                continue
            if lease.role == "coder" and info and tickets[lease.issue].open and info.status == "Todo":
                key = (project.repository, "card", lease.issue, "coder", lease.restarts)
                work = partial(actions.write_lease_card, self.tracking, project, lease.issue, lease.session.route)
                records.append({"repository": project.repository, "issue": lease.issue, "role": "coder",
                                "kind": "card", "attempt": lease.restarts, "tier": lease.session.tier,
                                "state": self._submit(key, work)})
            if info and lease.role != "advisor" and (reason := moves.get((lease.repository, lease.issue, lease.role))):
                records.append(self._move(project, lease, info, reason, seats, accounts, now))
            if info and (reason := last_calls.get((lease.repository, lease.issue, lease.role))):
                records.append(self._last_call(project, lease, reason))
        for action in decide(tickets.values(), leases, now):
            if action.issue in switching:
                continue
            lease = leases_by_key.get((action.issue, action.role))
            state = self._dispatch(project, action, infos[action.issue], lease, seats, accounts, now)
            records.append({"repository": project.repository, "issue": action.issue, "role": action.role,
                            "kind": action.kind, "attempt": action.attempt, "tier": action.tier, "state": state})
        if project.work_dir:
            records.append(self._sweep(project, now))
        return records

    def _sweep(self, project, now):
        """Scan in a job, delete evidence of long-closed issues, and report what the last scan found."""
        key = (project.repository, "sweep", 0, "loop", 0)
        state = self._submit(key, partial(self._sweep_job, project, now))
        with self._results_lock:
            done = self._sweeps.pop(project.repository, [])  # every finished scan is reported once
        last = {"closed": [], "strays": [], **done[-1]} if done else {}
        for name in ("removed", "errors"):
            last[name] = [item for result in done for item in result.get(name, [])]
        return {"repository": project.repository, "issue": 0, "role": "loop", "kind": "sweep", "attempt": 0,
                "tier": "-", "state": state, **last}

    def _sweep_job(self, project, now):
        def lookup(prefix):
            try:
                return self.tracking.issues_by_prefix(project.repository, prefix)
            except TrackingError as error:
                raise OSError(str(error)) from error

        try:
            result = sweep(project.root, project.work_dir, lookup, now)
        except OSError as error:  # one project's unreadable folder must not stop the others
            result = {"errors": [str(error)]}
        with self._results_lock:
            self._sweeps.setdefault(project.repository, []).append(result)

    def _release(self, project, lease):
        with advisor_lock(project.repository, lease.issue):
            released = release(self.orcas[lease.session.host], project, lease)
        if released:
            with self._results_lock:
                self._released.append({"repository": project.repository, "issue": lease.issue, "role": lease.role,
                                       "kind": "release", "attempt": lease.restarts, "tier": lease.session.tier,
                                       "state": "released: held"})

    def _dispatch(self, project, action, info, lease, seats, accounts, now):
        key = (project.repository, action.kind, action.issue, action.role, action.attempt)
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
        if action.kind == "release":
            restart_key = (project.repository, "restart", lease.issue, lease.role, lease.restarts + 1)
            if self.jobs.state(restart_key) == "running":
                return "waiting: restart in progress"
            return self._submit(key, partial(self._release, project, lease))
        if action.kind == "prompt":
            return self._submit(key, partial(actions.prompt, self.orcas[host], project, action, lease))
        seat = actions.claimed_seat(info.agent, accounts, action.tier) if claim else None
        if claim and seat is None:
            return "needs a decision: the claimed account is no longer configured"
        if seat is not None and actions.unreserved_off_host_claim(self.accounts, self.machine, project, action, seat):
            return f"needs a decision: the claim is on {seat.host}, off the loop host, where a goal-first agent cannot start"
        if seat is None:
            free = [account for account in actions.seatable(accounts, self.machine)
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

    def _sign_in_mail(self, dispatch):
        self.accounts.record_check(f"sign_in:{dispatch}", {"checked_at": self.clock()})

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
