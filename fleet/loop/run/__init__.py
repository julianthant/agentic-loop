from functools import partial
from os import environ
from threading import Lock
from time import time

from fleet.accounts.pick import SeatPick, extra_sessions, pick_seat
from fleet.accounts.usage import check_accounts, configured_usage
from fleet.config.project import ConfigError
from fleet.github.checkout import fast_forward
from fleet.loop.decide import DEAD_AGE, Action, decide, held_or_nonwork, waiting_on
from fleet.loop.decide.model_drift import model_drift
from fleet.loop.run import actions, custody_wake, full_suite, landing, log as decision_log, parking, reviews, rounds, tells
from fleet.loop.run.actions import Project, Seat
from fleet.loop.run.advisor import advisor_lock
from fleet.loop.run.backstop import STUCK_SECONDS, check_backstop, publish_backstop
from fleet.loop.run.closed import check_closed
from fleet.loop.run.custody import reconcile
from fleet.loop.run.dispatch import conflict_dispatches, dispatch_action
from fleet.loop.run.harness import observations, ping_host
from fleet.loop.run.inputs import TrackingError, read_ticket, release_reason_now
from fleet.loop.run.jobs import Jobs
from fleet.loop.run.pulls import MainPulls
from fleet.loop.run.questions import admit, mail_job, relay_late_answers, restart_mail_flags, waiting_sessions
from fleet.loop.run.release import release
from fleet.loop.run.restart import restart
from fleet.loop.run.seating import coders, seatable
from fleet.loop.run.stray_admission import check_admission
from fleet.loop.run.sweeps import check_sweep
from fleet.store import Lease, LeaseSession, StoreError, lease_activity, open_project
from fleet.store.accounts import AccountsStoreError
from fleet.store.authors import reviewer_exclusions
from fleet.store.parked import WAKING_STAGE
from fleet.store.questions import release_fence

INTERVAL = 60
POLL = 1
__all__ = ["INTERVAL", "Loop", "Project"]
class Loop:
    def __init__(self, projects, tracking, orcas, accounts, machine, *, run, paused=False, clock=time, jobs=None, log=print,
                 read_usage=None, pull=fast_forward, read_machine=None, log_actions=None):
        self.read_usage = read_usage or (lambda: check_accounts(accounts, self.machine))
        self.read_machine = read_machine
        self.local_host = machine["accounts"].get("local_host", "local")
        self.projects = list(projects)
        self.tracking = tracking
        self.orcas = dict(orcas)
        self.accounts = accounts
        self.machine = machine
        self.run_id = run
        self._pause_flag = paused
        self.paused = paused or machine.get("paused", False)
        self.clock = clock
        self.progress_window = max(1, int(environ.get("FLEET_PROGRESS_WINDOW_SECONDS", STUCK_SECONDS)))
        self.jobs = jobs or Jobs()
        self.log, self.log_actions = log, log_actions
        self.pull = pull
        self.pulls = MainPulls(lambda root, branch: self.pull(root, branch), accounts.path, clock, self._submit)
        self.hosts_down = set()
        self._hosts_lock = Lock()
        self.next_check_at, self._tried_request = 0, 0
        self._released, self._closed_pending, self._sweeps = [], {}, {}
        self.full_suite = full_suite.FullSuite(self)
        self._results_lock, self._seat_lock = Lock(), Lock()
        self._in_flight, self._live, self._seats = {}, (), None
        self._moves, self._last_calls, self._blocker_samples = {}, set(), {}

    def run(self, stop, poll=POLL):
        while not stop.is_set():
            try:
                request = self.accounts.check_state("loop")
                pending = request["request_id"] if request["pending"] else 0
                if pending and pending != self._tried_request or self.clock() >= self.next_check_at:
                    self._tried_request = pending or self._tried_request
                    self.check(pending)
            except Exception as error:
                self.log(f"fleet loop: check failed: {type(error).__name__}: {error}")
                self.next_check_at = self.clock() + INTERVAL
            stop.wait(poll)

    def check(self, request_id=0):
        with self._seat_lock:
            return self._check(request_id, [])

    def _check(self, request_id, seats):
        self._seats = seats
        now = self.clock()
        self.next_check_at = now + INTERVAL
        config_error = None
        if self.read_machine is not None:
            try:
                self.machine = self.read_machine()
            except (ConfigError, OSError, UnicodeError) as error:
                self.log(f"fleet loop: machine config reload failed: {error}")
                config_error = "Machine config reload failed. See the loop log for details."
            self.paused = self._pause_flag or self.machine["paused"]
        for host, orca in self.orcas.items():
            self.jobs.submit(("ping", host), partial(ping_host, host, orca, self.hosts_down, self._hosts_lock, self.log))
        self.read_usage()
        self._waiting, self._answered, self._linked = set(waiting_sessions(self.accounts.path, self.log)), {}, {}
        self._reviewer_answers = {}
        if self.local_host in self.orcas:
            self.jobs.submit(("mail",), mail_job(self.orcas[self.local_host], self.accounts.path, self.log, self.projects))
        self.jobs.submit(("late answers",), partial(relay_late_answers, self.projects, self.orcas, self.log, self.accounts.path))
        records = self.jobs.take_results()
        project_leases, move_requests = {}, set()
        for project in self.projects:
            try:
                with open_project(project.database, accounts=self.machine["accounts"]) as store:
                    store.expire_test_slots(now - DEAD_AGE)
                    project_leases[project.repository] = store.list_leases()
                    move_requests.update(store.move_requests())
                    self._answered[project.repository] = {issue for issue, role in store.answered_leases() if role == "coder"}
                    reviewers = {issue for issue, role in store.answered_leases() if role == "reviewer"}
                    self._reviewer_answers[project.repository] = (
                        reviewers, {issue for issue in reviewers if store.recoverable_hold(issue)})
                    self._linked[project.repository] = frozenset(store.question_holds())
                    self._waiting |= store.waiting_dispatches()
            except StoreError as error:
                self.log(f"fleet loop: {project.repository}: {error}")
            for key, work in observations(project, (row for row in project_leases.get(project.repository, ())
                                                         if row.stage != WAKING_STAGE), self.orcas,
                                          self._down(), self.accounts, self.clock):
                self.jobs.submit(key, work)
        self.jobs.submit(("seats",), partial(reconcile, self.orcas, self.accounts, self.machine["accounts"], self._down()))
        self._live = tuple(lease for leases in project_leases.values() for lease in leases)
        self._in_flight = {key: seat for key, seat in self._in_flight.items() if self.jobs.state(key) != "idle"}
        live_seats = [lease for lease in self._live if not lease.exited]
        seats.extend([*live_seats, *self._in_flight.values()])
        accounts = configured_usage(self.accounts, self.machine, now=now)
        over, extra, last = extra_sessions(accounts, live_seats, self.machine["limits"], now)
        moves = {(lease.repository, lease.issue, lease.role): reason for lease, reason in extra}
        last_calls = {(lease.repository, lease.issue, lease.role): reason for lease, reason in last}
        self._last_calls &= {lease.session.dispatch for lease, _ in last}
        live = {lease.session.dispatch: lease for leases in project_leases.values() for lease in leases}
        for dispatch in (self._moves.keys() | move_requests) - {lease.session.dispatch for lease, _ in extra}:
            lease = live.get(dispatch)
            if lease is None or dispatch not in move_requests:
                self._moves.pop(dispatch, None)
            elif not self.paused and lease.session.host not in self._down() and lease.session.host in self.orcas:
                self.jobs.submit(("resume", dispatch), partial(
                    self._resume, self.orcas[lease.session.host], self._project(lease), lease))
        with self._results_lock:
            records.extend(self._released)
            self._released = []
        for project in self.projects:
            records += self.pulls.check(project) + self.full_suite.check(project)
        prepared = []
        for project in self.projects:
            if project.repository not in project_leases:
                continue
            try:
                prepared.append((project, self.tracking.issues(project.repository)))
            except TrackingError as error:
                self.log(f"fleet loop: {error}")
        self._waiting |= custody_wake.exemptions(self, prepared, now)
        switching, snapshots = {}, {(project.repository.casefold(), row["number"]): row.get("state")
                                    for project, rows in prepared for row in rows}
        for project, rows in prepared:
            switches = self._switch_limited(project, rows, project_leases[project.repository], seats, accounts, now)
            switching[project.repository] = {record["issue"] for record in switches}
            records += switches
        accounts = configured_usage(self.accounts, self.machine, now=now)
        decisions = list(model_drift(self._live, now))
        decisions.extend(restart_mail_flags(self.accounts.path, self._live))
        for project, rows in prepared:
            work, flags = self._check_project(project, rows, project_leases[project.repository], seats, accounts,
                                                 switching[project.repository], moves, last_calls, now, snapshots)
            check_admission(self, project, rows, now)
            records += work
            decisions += flags
        with self._hosts_lock:
            down = sorted(self.hosts_down)
        result = {"checked_at": now, "next_check_at": self.next_check_at, "actions": records,
                  "hosts_down": down, "paused": self.paused, "decisions": decisions,
                  "over_threshold": [{"agent": agent, "account": account, "reason": reason}
                                     for (agent, account), reason in sorted(over.items())]}
        if request_id:
            result["request_id"] = request_id
        if config_error:
            result["config_error"] = config_error
        decision_log.record_check(self.accounts, result, self.log_actions)
        self.pulls.forget_reported()
        return result

    def _switch_limited(self, project, rows, leases, seats, accounts, now):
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
            if (lease.role != "coder" or lease.stage == WAKING_STAGE or ticket is None or not ticket.open
                    or held_or_nonwork(ticket) or self._held(lease)
                    or session.host in self._down() or session.host not in self.orcas or session.host not in project.hosts):
                continue
            account = next((a for a in accounts if a.key == actions.account_key(session)), None)
            life = lease_activity(lease.harness, now)
            reason = actions.switch_reason(self.orcas[session.host], self.accounts, lease, account, now, clock=self.clock,
                                           dead=lease.exited or life == "dead"
                                           or (life is None and now - lease.updated_at >= DEAD_AGE))
            if reason:
                accounts[:] = configured_usage(self.accounts, self.machine, now=now)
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
        free = [a for a in seatable(accounts, self.machine) if a.key.host == session.host]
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
        machine = self.machine

        def switch(current):
            actions.record_switch(self.accounts, project, lease, reason, seat, now, local=session.host == self.local_host)
            restart(self.orcas[session.host], self.orcas[session.host], self.accounts, project, info, seat,
                    action, lease, run=self.run_id, machine=machine, log=("switched_account", f"from {session.account}: {reason}"),
                    tracking_url=self.tracking.url if session.host != self.local_host else None)
        return {**record, "state": self._submit(key, partial(self._admit, project, lease, switch))
                + f": {reason}, to {seat.account}"}
    def _check_project(self, project, rows, leases, seats, accounts, switching, moves, last_calls, now, snapshots):
        tickets, infos = {}, {}
        for row in rows:
            ticket, info = read_ticket(row, self.machine["tiers"])
            tickets[ticket.issue], infos[ticket.issue] = ticket, info
        try:
            with open_project(project.database, accounts=self.machine["accounts"]) as store:
                states = store.ticket_rounds(project.repository)
                parked = store.parked_coders()
        except StoreError as error:
            self.log(f"fleet loop: {project.repository}: {error}")
            return [], []
        active = [lease for lease in leases if lease.stage != WAKING_STAGE
                  and (lease.issue not in states or states[lease.issue].state == "coding")]
        pending, planned_rounds, round_flags = rounds.plan(tickets, states, leases, now, *self._reviewer_answers.get(
            project.repository, ((), ())), evidence=rounds.blocker_states(self, project.repository, states, snapshots))
        round_flags += landing.flags(self, project, pending) + self.custody_flags.get(project.repository, [])
        try:
            flags = check_backstop(project, self.tracking, self.jobs, tickets, infos, active, now, self.log,
                                   self.orcas if not self.paused else {}, self.progress_window, self._admit) + round_flags
            publish_backstop(self.accounts, project.repository, flags)
        except (StoreError, AccountsStoreError) as error:
            self.log(f"fleet loop: {project.repository}: {error}")
            flags = round_flags
        if self.paused:
            return [], flags
        parking.maintain(self, project, parked, states, now)
        leases_by_key = {(lease.issue, lease.role): lease for lease in leases}
        records, fresh_reviews = [], conflict_dispatches(self, project, pending, infos, seats, accounts, now, parked)
        for lease in leases:
            info = infos.get(lease.issue)
            if lease.stage == WAKING_STAGE or lease.issue in switching or info and (
                    not tickets[lease.issue].open or held_or_nonwork(tickets[lease.issue])):
                continue
            round_state = states.get(lease.issue)
            if lease.role == "coder" and info and round_state and round_state.state == "coding":
                work = (partial(rounds.reconcile_card, self.tracking, project, lease.issue, lease.session)
                        if rounds.card_updates(tickets[lease.issue], info, lease) else None)
            elif lease.role == "coder" and info and info.status == "Todo":
                work = partial(actions.write_lease_card, self.tracking, project, lease.issue, lease.session.route)
            else:
                work = None
            if work is not None:
                key = (project.repository, "card", lease.issue, "coder", lease.restarts)
                records.append({"repository": project.repository, "issue": lease.issue, "role": "coder",
                                "kind": "card", "attempt": lease.restarts, "tier": lease.session.tier,
                                "state": self._submit(key, work)})
            if info and lease.role != "advisor" and (reason := moves.get((lease.repository, lease.issue, lease.role))):
                records.append(self._move(project, lease, info, reason, seats, accounts, now))
            if info and (reason := last_calls.get((lease.repository, lease.issue, lease.role))):
                records.append(self._last_call(project, lease, reason))
        planned = decide(tickets.values(), leases, now, self._waiting, self._answered.get(project.repository, set()),
                         linked=self._linked.get(project.repository, frozenset()))
        planned = [action for action in planned if action.issue not in states or action.kind == "release"
                   or action.kind != "start" and states[action.issue].state == "coding"
                   and leases_by_key[action.issue, action.role].stage != WAKING_STAGE] + planned_rounds
        closed, outcomes = check_closed(project, rows, leases, planned, self.jobs, self.tracking,
                                        self.orcas, self._down, self._closed_pending, self.log,
                                        accounts=self.machine["accounts"], rounds=states, check_store=self.accounts)
        records += outcomes
        for action in planned:
            if action.issue in switching or action.issue in closed:
                continue
            lease = leases_by_key.get((action.issue, action.role))
            record = {"repository": project.repository, "issue": action.issue, "role": action.role,
                      "kind": action.kind, "attempt": action.attempt, "tier": action.tier}
            round_state = states[action.issue] if action.kind in rounds.ROUND_KINDS else None
            dispatch = partial(dispatch_action, self, project, action, infos[action.issue], lease, seats, accounts, now,
                               record, round_state, parked.get(action.issue) if round_state else None)
            if action.kind == "review" and lease is None:
                fresh_reviews[action.issue] = record, dispatch
                continue
            state = dispatch()
            records.append({**record, "state": state + coders(action, self.machine, self._live, now, state)})
        reviews.settle_verdicts(self, project, leases, states.values(), pending, fresh_reviews, seats)
        if project.work_dir:
            records.append(check_sweep(project, self.tracking, self._submit, self._sweeps, self._results_lock, now))
        return records, flags

    def _release(self, project, lease, accounts):
        reason = partial(release_reason_now, self.tracking, project.repository, lease.issue, self.machine["tiers"])
        with advisor_lock(project.repository, lease.issue), release_fence(project.database, lease, reason()) as admitted:
            released = admitted and release(self.orcas[lease.session.host], project, lease, accounts=accounts, check_store=self.accounts)
        if released:
            with self._results_lock:
                self._released.append({"repository": project.repository, "issue": lease.issue, "role": lease.role,
                                       "kind": "release", "attempt": lease.restarts, "tier": lease.session.tier,
                                       "state": "released: held"})

    def _admit(self, project, lease, work, *, recovery=False):
        return admit(self.orcas.get(self.local_host), self.accounts.path, self.log, self.projects, project, lease, work,
                     accounts=self.machine["accounts"], recovery=recovery, clock=self.clock)

    def _project(self, lease):
        return next(project for project in self.projects if project.repository == lease.repository)

    def _held(self, lease):
        return (waiting_on(lease, self._waiting)
                or lease.role == "coder" and lease.issue in self._answered.get(lease.repository, ()))

    def _move(self, project, lease, info, reason, seats, accounts, now):
        record = {"repository": project.repository, "issue": lease.issue, "role": lease.role, "kind": "move",
                  "attempt": lease.restarts, "tier": lease.session.tier, "account": lease.session.account}
        host, dispatch = lease.session.host, lease.session.dispatch
        if host in self._down() or host not in self.orcas:
            return {**record, "state": "skipped: host down"}
        if self._held(lease):
            return {**record, "state": "waiting: open question"}
        others = [seat for seat in seats
                  if (seat.repository, seat.issue, seat.role) != (lease.repository, lease.issue, lease.role)]
        coder = next((seat for seat in others
                      if (seat.repository, seat.issue, seat.role) == (lease.repository, lease.issue, "coder")), None)
        excluded = coder.latest_coder_models if coder else None
        if lease.role == "reviewer":
            with open_project(project.database) as store:
                excluded = reviewer_exclusions(store, lease.issue, lease.commit, coder)
        if lease.role == "reviewer" and excluded is None:
            pick = SeatPick(wait_reasons=("no recorded author for the reviewed head",))
        else:
            free_accounts = [account for account in seatable(accounts, self.machine) if account.key.host == host]
            pick = pick_seat(lease.session.tier, info.kind, lease.role, self.machine["tiers"], free_accounts, others,
                             now=now, limits=self.machine["limits"], author_models=excluded or () if lease.role == "reviewer" else (),
                             excluded_models=excluded or () if lease.role != "reviewer" else ())
        free = pick.route is not None
        state = f"moving: {reason}" if free else f"resting: {reason}; " + "; ".join(pick.wait_reasons)
        if dispatch in self._moves and not free:
            self._moves[dispatch] = False
        elif dispatch not in self._moves or (free and not self._moves[dispatch]):
            def tell(current):
                if tells.tell_to_hand_off(self.orcas[host], current, reason, database=project.database):
                    self._moves[dispatch] = free
            self._submit((project.repository, "move", lease.issue, lease.role, dispatch),
                         partial(self._admit, project, lease, tell))
        return {**record, "state": state}
    def _resume(self, orca, project, lease):
        def tell(current):
            tells.tell_to_resume(orca, current, database=project.database)
            self._moves.pop(current.session.dispatch, None)
        self._admit(project, lease, tell)
    def _last_call(self, project, lease, reason):
        host, dispatch = lease.session.host, lease.session.dispatch
        state = f"handoff due: {reason}"
        if host in self._down() or host not in self.orcas:
            state = "skipped: host down"
        elif dispatch not in self._last_calls:
            def tell(current):
                tells.tell_to_write_handoff(self.orcas[host], current, reason)
                self._last_calls.add(dispatch)
            self._submit((project.repository, "last call", lease.issue, lease.role, dispatch),
                         partial(self._admit, project, lease, tell))
        return {"repository": project.repository, "issue": lease.issue, "role": lease.role, "kind": "last call",
                "attempt": lease.restarts, "tier": lease.session.tier, "account": lease.session.account,
                "state": state}

    def _submit(self, key, work):
        return "started" if self.jobs.submit(key, work) else self.jobs.state(key)

    def _down(self):
        with self._hosts_lock:
            return set(self.hosts_down)
