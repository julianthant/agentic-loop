from contextlib import suppress
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from time import time

from fleet.loop.decide import Action
from fleet.loop.decide.ui_review import skips_review
from fleet.loop.run import actions, gate_round, reviews, rounds, tells
from fleet.loop.run.custody import note_worker_refusal, quiet_hosts
from fleet.loop.run.execution import resume_allowed
from fleet.loop.run.harness import interrupt, restart_unless_live
from fleet.loop.run.inputs import unknown_tier
from fleet.loop.run.restart import restart
from fleet.loop.run.seating import coders, dispatch_seat
from fleet.loop.run.start_receipts import start_status
from fleet.loop.run.switch import switch_seats
from fleet.orca import OrcaError
from fleet.store import Lease, LeaseSession, StoreError, execution, open_project, ticket_capacity, ticket_groups


@dataclass
class NewWorktree:
    create: object
    database: Path
    issue: int
    host: str
    path: str | None = None
    created: str | None = None
    plan: dict | None = None

    def resolve(self):
        if self.path is None:
            with open_project(self.database) as store:
                try:
                    if self.plan:
                        ticket_groups.reserve(store, self.plan)
                    elif self.issue in ticket_groups.assignments(store):
                        raise StoreError("Issue already belongs to a planned ticket")
                except StoreError as error:
                    raise OrcaError(str(error)) from error
                try:
                    self.path = self.create(on_create=self.record_created, on_receipt=self.note_receipt)
                except (OrcaError, OSError, StoreError):
                    if self.plan and self.created is None:
                        ticket_groups.cancel_unused(store, self.issue)
                    raise
        return self.path

    def record_created(self, path):
        self.created = path

    def note_receipt(self, path, branch, head):
        with open_project(self.database) as store:
            store.own_worktree(self.issue, self.host, path, branch, head)


def conflict_dispatches(loop, project, pending, infos, seats, accounts, now, parked):
    found = {}
    for state in pending:
        if state.state != "ci_pending":
            continue
        record = {"repository": project.repository, "issue": state.issue, "role": "coder", "kind": "ci_retry",
                  "attempt": state.ci_rounds, "tier": state.tier}
        action = Action("ci_retry", state.issue, "coder", state.ci_rounds, state.tier)
        found[state.issue] = record, partial(start_conflict, loop, project, action, infos[state.issue], seats, accounts,
                                             now, record, parked.get(state.issue))
    return found


def start_conflict(loop, project, action, info, seats, accounts, now, record, parked):
    with open_project(project.database) as store:
        state = store.ticket_round(project.repository, action.issue)
    if state is None or not rounds.conflicted(state):
        return
    return dispatch_action(loop, project, action, info, None, seats, accounts, now, record, state, parked)


def dispatch_flags(loop, repository, tickets, leases):
    flags = [flag for flag in loop.launch_holds.values() if flag["repository"] == repository]
    coders = {lease.issue: lease.session.dispatch for lease in leases if lease.role == "coder"}
    for key, (dispatch, flag) in loop.allocation_flags.copy().items():
        repo, issue = key
        if repo != repository:
            continue
        if issue in tickets and tickets[issue].open and coders.get(issue) == dispatch:
            flags.append(flag)
        else:
            loop.allocation_flags.pop(key, None)
    return flags


def logged_refusal(loop, project, action, work, dispatch=None):
    key = (project.repository, action.issue)
    try:
        result = work()
    except OrcaError as error:
        allocation = getattr(error, "allocation", None)
        if allocation or (action.kind == "start" and error.refused):
            loop.log(f"fleet loop: {project.repository}#{action.issue} {action.kind} refused: {error}")
        if allocation:
            loop.allocation_flags.setdefault(key, (dispatch, {
                "repository": project.repository, "issue": action.issue, "tier": action.tier,
                "condition": "branch-allocation", "at": error.observed_at,
                "reason": f"Orca allocated {allocation['allocated']} for {allocation['requested']} "
                          f"(request {allocation['request']})"}))
        raise
    if action.kind == "start" or isinstance(result, LeaseSession):
        loop.allocation_flags.pop(key, None)
    return result


def defer_for_custody(work):
    try:
        return work()
    except actions.HostQuiet as error:
        return f"waiting: {error}"


def count_unproven_pane(accounts, issued):
    previous = accounts.check_state(f"pane:{issued}")["result"] or {}
    accounts.record_check(f"pane:{issued}", {"checked_at": time(), "count": previous.get("count", 0) + 1})


def check_saved_launch(accounts, request, issued, saved, run, host, authority):
    if (saved["run"], saved["host"]) != (run, host):
        raise OrcaError("this worker request belongs to a different Run or host")
    if authority and saved.get("brief") and not authority(saved["brief"]):
        if saved.get("prepare_base") is True and note_worker_refusal(accounts, request, issued):
            raise OrcaError("the follow-up grant changed before this launch was sent; the next check starts with the current brief")
        count_unproven_pane(accounts, issued)
        raise OrcaError("the follow-up grant changed after this launch was sent; it stays held and is not replayed")


def admit_coder_issue(check, orca, accounts, request, issued, *, safe_to_retire, retry=None):
    try:
        check()
    except actions.HostQuiet:
        if retry is not None and not safe_to_retire:
            with suppress(OrcaError, OSError):
                safe_to_retire = start_status(orca, retry).get("state") == "absent"
        if safe_to_retire:
            note_worker_refusal(accounts, request, issued)
        raise


def dispatch_action(loop, project, action, info, lease, seats, accounts, now, record, round_state=None, parked=None, project_rounds=None):
    key = (project.repository, action.kind, action.issue, action.role, action.attempt)
    starting = action.kind == "start" or action.kind in rounds.ROUND_KINDS
    if starting or action.kind == "restart":
        with open_project(project.database) as store:
            if execution.stopped(store):
                return "waiting: project stopped"
            if ticket_capacity.deferred(round_state) and not resume_allowed(store, action.issue):
                return "waiting: project execution paused or ticket on hold"
    if starting and (reason := unknown_tier(action.tier, loop.machine["tiers"])):
        return f"waiting: {reason}"
    down = loop._down()
    claim = actions.read_claim(info.agent) if action.kind == "start" else None
    host = round_state.host if round_state else lease.session.host if lease else None
    if claim:
        host = claim[1]
    if host and (host in down or host not in loop.orcas or host not in project.hosts):
        return "skipped: host down" if action.kind == "prompt" else "waiting: host down"
    if (state := loop.jobs.state(key)) != "idle":
        return state
    limit = loop.machine.get("project_limits", {}).get(project.repository)
    if limit is not None and (action.kind == "start" or ticket_capacity.deferred(round_state)):
        active = ticket_capacity.active(project_rounds or {}, (s for s in seats if s.repository == project.repository))
        if action.issue not in active and len(active) >= limit:
            return "waiting: project ticket limit"
    if action.kind == "release":
        restart_key = (project.repository, "restart", lease.issue, lease.role, lease.restarts + 1)
        if loop.jobs.state(restart_key) == "running":
            return "waiting: restart in progress"
        return loop._submit(key, partial(loop._release, project, lease, loop.machine["accounts"]))
    if action.kind == "prompt":
        return loop._submit(key, partial(loop._admit, project, lease, lambda current: tells.unless_parked(
            loop.tracking, project, current, partial(tells.prompt, loop.orcas[host], project, action))))
    if action.kind == "interrupt":
        work = partial(loop._admit, project, lease, lambda current: tells.unless_parked(
            loop.tracking, project, current,
            lambda _: interrupt(loop.orcas[host], project, lease, loop.clock, loop.machine["accounts"])))
        return "queued" if loop.jobs.submit(key, work, report=record) else loop.jobs.state(key)
    if action.kind == "review" and skips_review(info.kind, project.ui_review):
        return loop._submit(key, partial(reviews.clear_ui, loop, project, round_state))
    dead = lease if action.kind == "review" else None
    request = rounds.request_key(round_state, dead and dead.session.dispatch) if round_state else None
    saved = actions.saved_seat(loop.accounts, request) if round_state else None
    occupied = switch_seats(loop, seats)
    quiet = quiet_hosts(loop, loop.clock()) if starting and lease is None else set()
    available = (loop.orcas.keys() & project.hosts.keys()) - down
    if host in quiet or (quiet and available <= quiet):
        seat = "waiting: host quiet for a custody grant"
    elif action.kind == "review":
        seat = saved or reviews.pick(loop, info, round_state, occupied, accounts, now)
    else:
        seat = saved or dispatch_seat(loop.accounts, loop.machine, project, action, info, claim, accounts, occupied,
                                      available - quiet, host, now, lease)
    if getattr(seat, "host", None) in quiet:
        seat = "waiting: host quiet for a custody grant"

    def receipt(state):
        return state + coders(action, state, seat)

    def submit(work):
        return "starting" if loop.jobs.submit(key, work, report=record, retry=True) else loop.jobs.state(key)

    def coder_round():
        result = defer_for_custody(partial(rounds.start, loop, project, seat, action, round_state, parked))
        return receipt(result) if result else result

    if dead and reviews.exhausted(dead):
        return submit(partial(reviews.start, loop, project, info, None, action, round_state, dead))
    if isinstance(seat, str):
        if round_state and gate_round.renamed(round_state, info.gate):
            return submit(coder_round)
        if parked is not None and not parked.closed and round_state and action.role == "coder":
            return submit(coder_round)
        if action.kind == rounds.RESUME and round_state.key in loop.resume_holds:
            return submit(coder_round)
        return seat
    if seat.host in down:
        return "waiting: host down"
    held = Lease(action.issue, action.role, project.repository, "Coding", None,
                 LeaseSession("pending", "pending", seat.host, seat.account, seat.route, seat.tier),
                 0, now, now, None, 0)
    seats.append(held)
    loop._in_flight[key] = held
    if round_state:
        if action.kind == "review":
            return submit(partial(reviews.start, loop, project, info, seat, action, round_state, dead))
        return submit(coder_round)
    orca = loop.orcas[seat.host]
    if action.kind == "start":
        def run_start():
            start = partial(actions.start, loop.tracking, orca, loop.accounts, project, info, seat, action,
                            run=loop.run_id, machine=loop.machine,
                            before_reserve=partial(actions.admit_coder_start, loop, seat.host))
            logged_refusal(loop, project, action, start)
            return receipt("started")

        return submit(partial(defer_for_custody, run_start))
    work = partial(restart, orca, loop.orcas[host], loop.accounts, project, info, seat, action,
                   tracking=loop.tracking, run=loop.run_id, machine=loop.machine,
                   automatic=True, orcas={h: loop.orcas[h] for h in project.hosts if h in loop.orcas and h not in down},
                   tracking_url=loop.tracking.url if host != loop.local_host else None)
    started = receipt("started")

    def run_restart():
        def restart_active(current):
            return logged_refusal(loop, project, action, partial(
                tells.unless_parked, loop.tracking, project, current, work, recovery=True), current.session.dispatch)

        outcome = restart_unless_live(loop.orcas[host], project, lease, loop.accounts, loop.clock, restart_active,
                                      loop.machine["accounts"], partial(loop._admit, recovery=True))
        return started if isinstance(outcome, LeaseSession) else outcome

    return "queued" if loop.jobs.submit(key, run_restart, report=record) else loop.jobs.state(key)
