from time import time
from typing import NamedTuple

from fleet.config.machine import orca_account
from fleet.loop.decide import held_or_nonwork
from fleet.loop.decide.model_drift import REVIEWER_LIMIT
from fleet.loop.escalation import trusted
from fleet.loop.run import rounds
from fleet.loop.run.blocked import resolve_close
from fleet.loop.run.custody import (LAUNCH_HOLD_SECONDS, gone, note_worker_refusal, quiet_hosts, recover_start,
                                    replacement_lock, stop_confirmed, worker_request, worker_start_key)
from fleet.loop.run.ownership import guarded_close
from fleet.orca import OrcaError
from fleet.orca.failure import TERMINAL_GONE
from fleet.orca.launch import launched, listing_absent, local_execution_host
from fleet.store import open_project, seats
from fleet.store.verdicts import VERDICT_STAGE, legacy_verdicts

CLEAR = "clear"
PENDING = "pending"
REPLAY = "replay"
UNKNOWN = "unknown"
UNRESOLVED_DISPATCH = "unresolved launch dispatch"


class Replay(NamedTuple):
    attempt: object
    dead: object


def settle(loop, project, state, occupant):
    issue = state.issue
    hold = (project.repository, issue, "reviewer")
    with open_project(project.database) as store:
        attempt = store.review_attempt(issue)
        leases = [lease for lease in store.list_leases() if lease.issue == issue]
        answered = (issue, "reviewer") in store.answered_leases()
        current = store.ticket_round(project.repository, issue)
    if current != state or state.state != "reviewing":
        return "waiting: round or lease changed"
    dead = rounds.dead_reviewer(state, leases, loop.clock(), answered)
    if leases and not dead:
        loop.launch_holds.pop(hold, None)
        return "waiting: reviewer lease is live"
    starting = attempt if attempt and attempt.phase == "starting" else None
    launches = {}
    if starting:
        replayable = not leases or dead.session.dispatch == starting.expected
        launches[starting.request] = launch_custody(loop, project, state, starting.request, attempt=True,
                                                    replayable=replayable)
    replay = starting is not None and launches[starting.request] == REPLAY
    if not replay:
        upcoming = rounds.request_key(state, dead and dead.session.dispatch)
        if upcoming not in launches:
            launches[upcoming] = launch_custody(loop, project, state, upcoming, attempt=False, replayable=True)
    if PENDING in launches.values():
        return "waiting: reviewer launch unconfirmed"
    incumbent = dead.session.dispatch if dead else starting and starting.expected
    unproven = [f"the launch for {request}" for request, status in launches.items() if status == UNKNOWN]
    if not incumbent_exited(loop, dead, incumbent, occupant):
        unproven.insert(0, f"the exit of {incumbent}")
    if unproven:
        loop.launch_holds[hold] = {
            "repository": project.repository, "issue": issue, "tier": state.tier, "condition": "review-start",
            "at": loop.launch_holds.get(hold, {}).get("at", loop.clock()),
            "reason": f"reviewer for {state.head_sha[:7]} waits for proof of {' and '.join(unproven)} "
                      f"(request {next(iter(launches))})"}
        return "waiting: reviewer exit unconfirmed"
    loop.launch_holds.pop(hold, None)
    if replay:
        return Replay(starting, dead)
    if starting:
        release(project, issue, starting.request, settled=True)
    return CLEAR


def exhausted(lease):
    return lease.stage != VERDICT_STAGE and lease.restarts + 1 >= REVIEWER_LIMIT


def give_up(project, state, lease):
    reason = (f"{lease.restarts + 1} reviewers for {state.head_sha[:7]} exited without a verdict: "
              "choose how to review this head")
    with open_project(project.database) as store:
        if not store.give_up_review(state, lease.session, reason):
            return "waiting: round or lease changed"
    return "released: reviewer limit reached"


def incumbent_exited(loop, dead, dispatch, occupant):
    if not dispatch:
        return True
    if dead:
        host, terminal = dead.session.host, dead.session.terminal
    else:
        known = loop.accounts.reservations(seats.unique_stop_evidence, dispatch)
        host, terminal = known.get("host"), known.get("terminal")
    if not (host and terminal) or host in loop._down() or (orca := loop.orcas.get(host)) is None:
        return False
    if not launched(dispatch) and gone(orca, dispatch, {"terminal": terminal}):
        return True
    return stop_reviewer(orca, loop.accounts, dispatch, terminal, host=host, owner=occupant, local_host=loop.local_host)


def stop_reviewer(orca, accounts, dispatch, terminal, *, host, owner, local_host):
    if accounts.reservations(seats.verified_exit, dispatch, host, terminal):
        return True
    known = accounts.reservations(seats.stop_evidence, dispatch, host, terminal)

    def stale_exit():
        if not known.get("worktree"):
            return False
        listing = orca.call("terminal", "list", "--worktree", f"path:{known['worktree']}", "--limit", "1000")
        execution = known["execution_host"] or local_execution_host(host, local_host)
        if not listing_absent(listing, terminal, known["pane"], execution, dispatch,
                              require_identity=True, pane_identity=True):
            return False
        return accounts.reservations(seats.confirm_replacement, known["request"], dispatch, host, terminal, time())

    try:
        if known.get("uncertain") == "worker close unconfirmed" and not launched(dispatch):
            if resolve_close(orca, accounts, known):
                return True
        if known.get("uncertain") == "worker close unconfirmed" or launched(dispatch):
            return check_terminal(accounts, orca, known, owner, stale_exit)
        return stop_confirmed(orca, accounts, dispatch, terminal, owner=owner, host=host, on_stale=stale_exit)
    except OrcaError:
        return False


def check_terminal(accounts, orca, worker, occupant, stale_exit):
    if not worker or worker["uncertain"] not in (None, "worker close unconfirmed"):
        return False
    dispatch, terminal = worker["dispatch"], worker["terminal"]
    try:
        if worker["uncertain"] or not (worker["pane"] and worker["worktree"]):
            orca.show_terminal(terminal, timeout=10)
            return False
        guarded_close(orca, terminal, action="exact", accounts=accounts, dispatch=dispatch, owner=occupant)
    except OrcaError as error:
        if error.code in TERMINAL_GONE:
            return stale_exit()
        return False
    accounts.reservations(seats.record_exit, dispatch, time(), host=worker["host"], terminal=terminal)
    return True


def stop_reserved_reviewer(orca, loop, request, dispatch, terminal, host):
    accounts = loop.accounts
    issued = worker_request(accounts, request)
    worker = accounts.reservations(seats.replacement_worker, worker_start_key(issued))
    if not worker or (worker["dispatch"], worker["host"], worker["terminal"]) != (dispatch, host, terminal):
        return False
    if not stop_reviewer(orca, accounts, dispatch, terminal, host=host, owner=None, local_host=loop.local_host):
        return False
    return note_worker_refusal(accounts, request, issued, dispatch=dispatch)


def launch_custody(loop, project, state, request, *, attempt, replayable):
    issued = worker_request(loop.accounts, request)
    key = worker_start_key(issued)
    saved = loop.accounts.check_state(key)["result"]
    if not saved:
        if attempt:
            note_worker_refusal(loop.accounts, request, issued, unissued=True)
        return CLEAR
    host = saved["host"]
    worker = loop.accounts.reservations(seats.replacement_worker, key)
    if worker and worker["exited_at"] is not None:
        dispatch = worker["dispatch"]
        loop.accounts.reservations(seats.confirm_replacement, key, dispatch, worker["host"], worker["terminal"],
                                   worker["exited_at"])
        note_worker_refusal(loop.accounts, request, issued, dispatch=dispatch)
        return CLEAR
    flagged = {row["uncertain"] for row in loop.accounts.reservations(seats.replacements, key)} - {None}
    if worker:
        flagged.discard("worker close unconfirmed")
    if flagged and not (attempt and replayable and worker is None and flagged == {UNRESOLVED_DISPATCH}):
        return UNKNOWN
    if host in loop._down() or (orca := loop.orcas.get(host)) is None:
        return UNKNOWN
    if worker is None:
        if loop.clock() - saved["checked_at"] < LAUNCH_HOLD_SECONDS:
            return PENDING
        if replayable and same_seat(loop, project, state, saved):
            return REPLAY
        result = recover_start(orca, loop.accounts, request, issued, saved, state.worktree,
                               f"#{state.issue} reviewer", quiet=host in quiet_hosts(loop, loop.clock()))
        if result.status == "uncertain":
            return UNKNOWN
        if result.status == "gone":
            note_worker_refusal(loop.accounts, request, issued)
            return CLEAR
        worker = result.worker
        loop.accounts.reservations(seats.note_dispatch, key, worker["dispatch"], terminal=worker["terminal"], host=host,
                                   worktree=state.worktree, pane=worker.get("pane"),
                                   execution_host=worker.get("execution_host") or saved.get("execution_host"))
    dispatch = worker["dispatch"]
    if worker.get("host") and worker["host"] != host:
        return UNKNOWN
    if not launched(dispatch) and gone(orca, dispatch, worker):
        note_worker_refusal(loop.accounts, request, issued, dispatch=dispatch)
        return CLEAR
    return CLEAR if stop_reserved_reviewer(orca, loop, request, dispatch, worker["terminal"], host) else UNKNOWN


def same_seat(loop, project, state, intent):
    host, account = intent["host"], intent["account"]
    configured = loop.machine["accounts"].get(account, {})
    return (host in project.hosts and host in configured.get("hosts", ())
            and intent["route"].split("/")[0] == configured.get("agent")
            and intent["orca_account"] == orca_account(loop.machine, account)
            and (intent["run"], host, intent["tier"]) == (loop.run_id, state.host, state.tier))


def release(project, issue, request, *, settled=False):
    with open_project(project.database) as store:
        store.release_attempt(issue, request, settled=settled)
        if settled:
            store.cancel_replacement(request)


def loop_attempt(project, issue):
    with open_project(project.database) as store:
        attempt = store.review_attempt(issue)
    return attempt if attempt and attempt.owner == "loop" else None


def start_ended(accounts, request):
    key = worker_start_key(worker_request(accounts, request))
    if not accounts.check_state(key)["result"]:
        return True
    worker = accounts.reservations(seats.replacement_worker, key)
    return bool(worker and worker["exited_at"] is not None)


def forget_attempt(accounts, project, issue):
    if not loop_attempt(project, issue):
        return True
    try:
        with replacement_lock(project.database, issue, "reviewer", blocking=False):
            attempt = loop_attempt(project, issue)
            if not attempt:
                return True
            if attempt.phase == "starting" and not start_ended(accounts, attempt.request):
                return False
            with open_project(project.database) as store:
                store.drop_loop_attempt(issue, attempt.request)
                store.cancel_replacement(attempt.request)
            return True
    except BlockingIOError:
        return False


def stop_start(loop, project, host, issue, request, dispatch, terminal):
    with open_project(project.database) as store:
        if not store.stop_attempt(issue, request, dispatch):
            return
    if host in loop._down() or (orca := loop.orcas.get(host)) is None:
        return
    if stop_reserved_reviewer(orca, loop, request, dispatch, terminal, host):
        release(project, issue, request, settled=True)


def has_verdict(store, state, fresh):
    return bool(store.canonical_verdict(*state.key, state.head_sha)
                or legacy_verdicts(trusted(fresh.get("comments") or []), state.head_sha))


def skipped_review(state, ticket, leased):
    if state.blocked:
        return state.blocked
    if state.issue in leased:
        return "ticket still leased"
    if not ticket or not ticket.open:
        return "ticket unavailable or closed"
    if held_or_nonwork(ticket):
        return "ticket held or not a work item"
    if ticket.open_blockers:
        return "blocked by " + ", ".join(f"#{number}" for number in ticket.open_blockers)
    if not state.coder_route:
        return "no recorded author for the reviewed head"
    return "ticket changing seats or closing"
