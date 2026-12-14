from dataclasses import replace
from functools import partial
from os import environ
from threading import Lock
from time import time

from fleet.accounts.pick import SeatPick, extra_sessions, pick_seat
from fleet.accounts.usage import check_accounts, configured_usage
from fleet.config.project import ConfigError
from fleet.github.checkout import fast_forward
from fleet.loop.decide import DEAD_AGE, decide, held_or_nonwork, waiting_on
from fleet.loop.decide.model_drift import model_drift
from fleet.loop.run import actions, custody_wake, dependency_resume, full_suite, landing, log as decision_log, parking, restart, reviews, rounds, tells
from fleet.loop.run.actions import Project
from fleet.loop.run.advisor import advisor_lock
from fleet.loop.run.backstop import STUCK_SECONDS, check_backstop, publish_backstop
from fleet.loop.run.closed import check_closed, closed_flags
from fleet.loop.run.custody import prune_launch_holds, reconcile, uncertain_replacements, worker_request
from fleet.loop.run.dispatch import conflict_dispatches, dispatch_action, dispatch_flags
from fleet.loop.run.harness import observations, ping_host
from fleet.loop.run.inputs import TrackingError, read_ticket, release_reason_now
from fleet.loop.run.jobs import Jobs
from fleet.loop.run.pulls import MainPulls
from fleet.loop.run.questions import admit, mail_job, relay_late_answers, restart_mail_flags, waiting_sessions
from fleet.loop.run.release import release, requeue_idle, requeue_released
from fleet.loop.run.seating import seatable
from fleet.loop.run.stray_admission import check_admission
from fleet.loop.run.sweeps import check_sweep
from fleet.loop.run.switch import switch_limited, switch_seats
from fleet.store import StoreError, lease_activity, open_project
from fleet.store.accounts import AccountsStoreError
from fleet.store.authors import reviewer_exclusions
from fleet.store.parked import WAKING_STAGE
from fleet.store.releases import release_fence

INTERVAL = 60
POLL = 1
MAIL_JOIN = 5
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
        self._pause_flag, self.paused = paused, paused or machine.get("paused", False)
        self.clock = clock
        self.launch_holds, self.allocation_flags, self.resume_holds = {}, {}, {}
        self.progress_window = max(1, int(environ.get("FLEET_PROGRESS_WINDOW_SECONDS", STUCK_SECONDS)))
        self.jobs = jobs or Jobs()
        self.log, self.log_actions = log, log_actions
        for orca in orcas.values():
            orca.log = log
        self.pull = pull
        self.pulls = MainPulls(lambda root, branch: self.pull(root, branch), accounts.path, clock, self._submit)
        self.hosts_down = set()
        self._hosts_lock = Lock()
        self.next_check_at, self._tried_request = 0, 0
        self._released, self._closed_pending, self._closed_pulls, self._sweeps = [], {}, {}, {}
        self.full_suite = full_suite.FullSuite(self)
        self._results_lock, self._seat_lock = Lock(), Lock()
        self._in_flight, self._live, self._seats = {}, (), None
        self._switches = {}
        self._moves, self._last_calls, self._blocker_samples = {}, {}, {}

    def run(self, stop, poll=POLL):
        while not stop.is_set():
            try:
                request = self.accounts.check_state("loop")
                pending = request["request_id"] if request["pending"] else 0
                if pending and pending != self._tried_request or self.clock() >= self.next_check_at:
                    self._tried_request = pending or self._tried_request
                    self.check(pending)
                else:
                    custody_wake.nudge(self)
                if self._reload_exit():
                    return
            except Exception as error:
                self.log(f"fleet loop: check failed: {type(error).__name__}: {error}")
                self.next_check_at = self.clock() + INTERVAL
            stop.wait(poll)

    def _reload_exit(self):
        from fleet.loop.run.binding import coordinator
        from fleet.tracking.supervise.code import record_loop_exit, recorded_code
        if not recorded_code(self.accounts)["stale"]:
            return False
        with self.jobs._lock:
            if any(job["running"] for job in self.jobs._jobs.values()):
                return False
        self.log("fleet loop: the checkout moved past the commit this loop started from; exiting")
        try:
            record_loop_exit(self.accounts, self.clock(), coordinator(self.accounts))
        except AccountsStoreError:
            pass
        return True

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
            self.jobs.submit(("mail",), mail_job(self.orcas[self.local_host], self.accounts.path, self.log,
                                                  self.projects, self.tracking))
        self.jobs.submit(("late answers",), partial(relay_late_answers, self.projects, self.orcas, self.log, self.accounts.path))
        records = self.jobs.take_results()
        project_leases, move_requests, uncertain = {}, set(), []
        for project in self.projects:
            try:
                uncertain.extend(dict(repository=project.repository, **row) for row in self.accounts.uncertain_launches(project.database))
                with open_project(project.database, accounts=self.machine["accounts"]) as store:
                    store.expire_test_slots(now - DEAD_AGE)
                    leases = project_leases[project.repository] = store.list_leases()
                    restart.queue_publications(self, project, store, leases)
                    uncertain.extend(uncertain_replacements(store, self.accounts, leases))
                    move_requests.update(store.move_requests())
                    self._answered[project.repository] = {issue for issue, role in store.answered_leases() if role == "coder"}
                    reviewers = {issue for issue, role in store.answered_leases() if role == "reviewer"}
                    self._reviewer_answers[project.repository] = reviewers, {i for i in reviewers if store.recoverable_hold(i)}
                    self._linked[project.repository] = frozenset(store.question_holds())
                    self._waiting |= store.waiting_dispatches()
            except (StoreError, AccountsStoreError) as error:
                self.log(f"fleet loop: {project.repository}: {error}")
            leases = (row for row in project_leases.get(project.repository, ()) if row.stage != WAKING_STAGE)
            for key, work in observations(project, leases, self.orcas, self._down(), self.accounts, self.clock, self.jobs):
                self.jobs.submit(key, work)
        self.jobs.submit(("seats",), partial(reconcile, self.orcas, self.accounts, self.machine["accounts"], self._down()))
        self._live = tuple(lease for leases in project_leases.values() for lease in leases)
        self._in_flight = {key: seat for key, seat in self._in_flight.items() if self.jobs.state(key) != "idle"}
        live_seats = [lease for lease in self._live if not lease.exited]
        seats.extend([*live_seats, *self._in_flight.values()])
        accounts = configured_usage(self.accounts, self.machine, now=now)
        threshold_seats = [replace(lease, updated_at=now)
                           if lease.role == "coder" and lease.session.dispatch in self._last_calls
                           and lease_activity(lease.harness, now) == "idle"
                           else lease for lease in live_seats]
        over, extra, last = extra_sessions(accounts, threshold_seats, self.machine["limits"], now)
        moves = {(lease.repository, lease.issue, lease.role): reason for lease, reason in extra}
        last_calls = {lease.session.dispatch: reason for lease, reason in last}
        for dispatch in self._last_calls.keys() - last_calls.keys():
            self._last_calls.pop(dispatch, None)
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
            switches = switch_limited(self, project, rows, project_leases[project.repository], seats, accounts, now,
                                      last_calls=last_calls)
            switching[project.repository] = {record["issue"] for record in switches}
            records += switches
        accounts = configured_usage(self.accounts, self.machine, now=now)
        decisions = list(model_drift(self._live, now))
        decisions.extend(restart_mail_flags(self.accounts.path, self._live))
        self.jobs.join(("mail",), MAIL_JOIN)
        for project, rows in prepared:
            work, flags = self._check_project(project, rows, project_leases[project.repository], seats, accounts,
                                                 switching[project.repository], moves, last_calls, now, snapshots)
            check_admission(self, project, rows, now)
            records += work
            decisions += flags
        with self._hosts_lock:
            down = sorted(self.hosts_down)
        result = {"checked_at": now, "next_check_at": self.next_check_at, "actions": records,
                  "hosts_down": down, "paused": self.paused, "decisions": decisions, "uncertain_replacements": uncertain,
                  "over_threshold": [{"agent": agent, "account": account, "reason": reason}
                                     for (agent, account), reason in sorted(over.items())]}
        if request_id:
            result["request_id"] = request_id
        if config_error:
            result["config_error"] = config_error
        decision_log.record_check(self.accounts, result, self.log_actions)
        self.pulls.forget_reported()
        return result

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
        parked_issues = tells.parked_issues(rows, states, leases)
        answered = self._answered.get(project.repository, set())
        pending, planned_rounds, round_flags = rounds.plan(tickets, states, leases, now, *self._reviewer_answers.get(
            project.repository, ((), ())), evidence=dependency_resume.blocker_states(self, project.repository, states, snapshots))
        prune_launch_holds(self, project.repository, states, tickets, leases)
        round_flags += landing.flags(self, project, pending) + self.custody_flags.get(project.repository, []) + dispatch_flags(
            self, project.repository, tickets, leases) + dependency_resume.resume_flags(self, project.repository, states, planned_rounds) + closed_flags(project, rows, states, self._closed_pulls)
        planned = decide(tickets.values(), leases, now, self._waiting, answered,
                         linked=self._linked.get(project.repository, frozenset()))
        held_starts = set()
        for action in planned:
            if action.kind == "start" and (claim := actions.read_claim(infos[action.issue].agent)):
                request = actions.request_key(project, action, claim=claim[0])
                issued = worker_request(self.accounts, request)
                pane = self.accounts.check_state(f"pane:{issued}")["result"]
                if pane and pane["count"] >= 3:
                    round_flags.append({"repository": project.repository, "issue": action.issue, "tier": action.tier,
                                        "condition": "unprovable-pane", "at": pane["checked_at"],
                                        "reason": f"worker pane may still be live for request {issued}"})
                    held_starts.add(action.issue)
        try:
            flags = check_backstop(project, self.tracking, self.jobs, tickets, infos, active, now, self.log,
                                   self.orcas if not self.paused else {}, self.progress_window, self._admit,
                                   snapshots, partial(dependency_resume.fresh_blocker_state, self), self.accounts) + round_flags
            publish_backstop(self.accounts, project.repository, flags)
        except (StoreError, AccountsStoreError) as error:
            self.log(f"fleet loop: {project.repository}: {error}")
            flags = round_flags
        if self.paused:
            return [], flags
        parking.maintain(self, project, parked, states, now)
        leases_by_key = {(lease.issue, lease.role): lease for lease in leases}
        idle = self._requeue_idle(project, tickets, infos, leases, states.keys() | parked.keys() | switching)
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
            if info and (reason := last_calls.get(lease.session.dispatch)):
                records.append(self._last_call(project, lease, reason))
        planned = [action for action in planned if action.issue not in parked_issues or action.kind in ("start", "release")
                   or action.kind == "restart" and action.issue in answered]
        planned = [action for action in planned if action.issue not in states or action.kind == "release"
                   or action.kind != "start" and states[action.issue].state == "coding"
                   and leases_by_key[action.issue, action.role].stage != WAKING_STAGE] + planned_rounds
        closed, outcomes = check_closed(project, rows, leases, planned, self.jobs, self.tracking,
                                        self.orcas, self._down, self._closed_pending, self._closed_pulls, self.log,
                                        accounts=self.machine["accounts"], rounds=states, check_store=self.accounts)
        records += outcomes
        for action in planned:
            if action.issue in switching or action.issue in closed:
                continue
            if action.kind == "start" and action.issue in held_starts:
                continue
            lease = leases_by_key.get((action.issue, action.role))
            if (action.kind == "prompt" and action.role == "coder" and lease.session.dispatch in last_calls
                    and lease_activity(lease.harness, now) == "idle"):
                continue
            record = {"repository": project.repository, "issue": action.issue, "role": action.role,
                      "kind": action.kind, "attempt": action.attempt, "tier": action.tier}
            round_state = states[action.issue] if action.kind in rounds.ROUND_KINDS else None
            dispatch = partial(dispatch_action, self, project, action, infos[action.issue], lease, seats, accounts, now,
                               record, round_state, parked.get(action.issue) if round_state else None)
            if action.kind == "review" and lease is None:
                fresh_reviews[action.issue] = record, dispatch
                continue
            records.append({**record, "state": dispatch()})
        records += reviews.settle_verdicts(self, project, leases, states, pending, fresh_reviews, seats, tickets)
        if project.work_dir:
            records.append(check_sweep(project, self.tracking, self._submit, self._sweeps, self._results_lock, now))
        return records + idle, flags

    def _release(self, project, lease, accounts):
        reason = partial(release_reason_now, self.tracking, project.repository, lease.issue, self.machine["tiers"])
        with advisor_lock(project.repository, lease.issue):
            with release_fence(project.database, lease, reason()) as admitted:
                released = admitted and release(self.orcas[lease.session.host], project, lease, accounts=accounts,
                                                check_store=self.accounts)
            written = requeue_released(self.tracking, project, lease.issue) if released else []
        if not released:
            return
        record = {"repository": project.repository, "issue": lease.issue, "role": lease.role,
                  "attempt": lease.restarts, "tier": lease.session.tier}
        with self._results_lock:
            self._released.append(record | {"kind": "release", "state": "released: held"})
            if written:
                self._released.append(record | {"kind": "card", "state": f"requeued: {', '.join(written)}"})

    def _requeue_idle(self, project, tickets, infos, leases, busy):
        repo, busy = project.repository, busy | {lease.issue for lease in leases}
        records = []
        for issue, info in sorted(infos.items()):
            if (info.status != "In Progress" or not tickets[issue].open or issue in busy
                    or self.jobs.state((repo, "start", issue, "coder", 0)) == "running"):
                continue
            key = (repo, "card", issue, "coder", "requeue")
            records.append({"repository": repo, "issue": issue, "role": "coder", "kind": "card", "attempt": 0,
                            "tier": tickets[issue].tier,
                            "state": self._submit(key, partial(requeue_idle, self.tracking, project, issue))})
        return records

    def _admit(self, project, lease, work, *, recovery=False, carry_answers=True):
        return admit(self.orcas.get(self.local_host), self.accounts.path, self.log, self.projects, project, lease, work,
                     accounts=self.machine["accounts"], recovery=recovery, carry_answers=carry_answers,
                     clock=self.clock, tracking=self.tracking)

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
        others = [seat for seat in switch_seats(self, seats)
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
                             excluded_models=excluded or () if lease.role != "reviewer" else (), split=self.machine.get("split"))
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
                self._last_calls[dispatch] = self.clock()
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
