from functools import partial

from fleet.accounts.pick import pick_seat
from fleet.loop.decide import held_or_nonwork
from fleet.loop.decide.ui_review import skips_review
from fleet.loop.escalation import trusted
from fleet.loop.issue import decision_issue
from fleet.loop.run import actions, rounds, settlement
from fleet.loop.run.ticket_groups import verify_group
from fleet.loop.run.advisor import advisor_lock
from fleet.loop.run.briefs import reviewer_brief
from fleet.loop.run.custody import (exited, note_brief, note_worker_refusal, quiet_hosts,
                                    recover_start, recovered_account, replacement_lock, saved_intent,
                                    worker_request, worker_start_key)
from fleet.loop.run.inputs import read_ticket
from fleet.loop.run.log import safe_job_message
from fleet.loop.run.review_custody import (CLEAR, UNRESOLVED_DISPATCH, Replay, exhausted, give_up, has_verdict, release,
                                           same_seat, settle, skipped_review, stop_reviewer, stop_start)
from fleet.loop.run.seating import seatable
from fleet.orca import OrcaError
from fleet.orca.launch import launched
from fleet.orca.worker_environment import lease_environment, publish_environment
from fleet.store import LeaseSession, open_project, seats
from fleet.store.ci_skips import withdraw_ci_skip
from fleet.store.ticket_groups import assignments
from fleet.store.tickets import PUBLISHING, SETTLING
from fleet.store.verdicts import VERDICT_STAGE, legacy_verdicts

START_IN_PROGRESS = "reviewer start already in progress"
WAIT_FOR_LEASE = (
    'Before using your lease, wait for Fleet to publish it with '
    '`fleet bounded 180 sh -c \'until [ -n "$(fleet lease show "$ORCA_TERMINAL_HANDLE")" ]; '
    'do sleep 1; done\'`. Run `fleet lease update` after that command succeeds.'
)


def author_models(state):
    return (state.coder_route.split("/")[1],) if state.coder_route else ()


def pick(loop, info, state, seats, accounts, now):
    free = [account for account in seatable(accounts, loop.machine) if account.key.host == state.host]
    chosen = pick_seat(state.tier, info.kind, "reviewer", loop.machine["tiers"], free, seats, now=now,
                       limits=loop.machine["limits"], host=state.host, author_models=author_models(state))
    if chosen.route is None:
        return "waiting: " + "; ".join(chosen.wait_reasons)
    return actions.Seat(chosen.account.host, chosen.account.account, chosen.route, state.tier,
                        same_model_fallback=chosen.same_model_fallback)


def clear_ui(loop, project, state):
    with open_project(project.database) as store:
        attempt = store.review_attempt(state.issue)
        if (not attempt or attempt.phase != "starting") and store.match_unleased_round(state) \
                and rounds.current_head(store, state) and not withdraw_ci_skip(store, state):
            store.clear_review(state)


def start(loop, project, info, seat, action, state, dead=None):
    occupant = (project.database, state.issue, "reviewer")
    try:
        with replacement_lock(*occupant, blocking=False):
            return start_review(loop, project, seat, state, dead, occupant)
    except BlockingIOError:
        return f"waiting: {START_IN_PROGRESS}"


def reviewable(store, state, dead, ticket, info, ui_review=True):
    return (ticket.open and not ticket.open_blockers and not skips_review(info.kind, ui_review)
            and info.branch == state.branch
            and (not held_or_nonwork(ticket) or dead and store.recoverable_hold(state.issue)
                 and not held_or_nonwork(ticket, frozenset({state.issue}))))


def start_review(loop, project, seat, state, dead, occupant, *, recovering=False):
    with open_project(project.database) as store:
        attempt = store.review_attempt(state.issue)
    if not recovering and attempt and attempt.phase == "starting" and state.state != "reviewing":
        return f"waiting: {START_IN_PROGRESS}"
    if blocked := review_blocked(loop, project, state, dead):
        return blocked
    if state.state == "reviewing" and (held := recover_review(loop, project, state, occupant)) != CLEAR:
        return held
    if dead and exhausted(dead):
        return give_up(project, state, dead)
    return launch_review(loop, project, seat, state, dead, occupant, recovering=recovering)


def review_blocked(loop, project, state, dead):
    row = decision_issue(loop.tracking, *state.key)
    ticket = read_ticket(row, loop.machine["tiers"])
    if ticket[1].plan:
        verify_group(loop.tracking, project.repository, row, ticket[1].plan)
    with open_project(project.database) as store:
        if not reviewable(store, state, dead, *ticket, project.ui_review):
            return "waiting: ticket no longer reviewable"
        if not (store.match_dead_review(state, dead.session) if dead else store.match_unleased_round(state)):
            return "waiting: round or lease changed"
        if not rounds.current_head(store, state):
            return "waiting: branch head moved"


def recover_review(loop, project, state, occupant):
    held = settle(loop, project, state, occupant)
    if not isinstance(held, Replay):
        return held
    if blocked := review_blocked(loop, project, state, held.dead):
        return blocked
    seat = actions.saved_seat(loop.accounts, held.attempt.request)
    return launch_review(loop, project, seat, state, held.dead, occupant, recovering=True, replay=held.attempt)


def launch_review(loop, project, seat, state, dead, occupant, *, recovering, replay=None):
    repo, issue = state.key
    run = loop.run_id
    orca = loop.orcas[seat.host]
    excluded = author_models(state)
    with open_project(project.database) as store:
        plan = assignments(store).get(issue)
    kind = read_ticket(decision_issue(loop.tracking, repo, issue), loop.machine["tiers"])[1].kind
    brief = reviewer_brief(repo, issue, state.head_sha, plan, kind=kind) + "\n" + WAIT_FOR_LEASE
    outgoing = dead and dead.session
    request = replay.request if replay else rounds.request_key(state, outgoing and outgoing.dispatch)
    if not replay:
        with open_project(project.database) as store:
            if not store.claim_loop_review(state, request, outgoing):
                return "waiting: reviewer claim unavailable"
        if not recovering and not outgoing:
            issued = worker_request(loop.accounts, request)
            previous = loop.accounts.reservations(seats.replacement_worker, worker_start_key(issued))
            if previous and previous["exited_at"] is not None:
                if not note_worker_refusal(loop.accounts, request, issued, dispatch=previous["dispatch"]):
                    release(project, issue, request)
                    return "waiting: reviewer request changed"

    def admit():
        if dead is None and seat.host in quiet_hosts(loop, loop.clock()):
            raise OrcaError("host quiet for a custody grant")
        legacy = () if dead else observed(loop, state)
        with open_project(project.database) as store:
            if replay and not dead:
                admitted = (store.review_attempt(issue) == replay and store.match_unleased_round(state)
                            and not store.verdict_blocks_review(state, legacy))
            else:
                admitted = store.admit_loop_review(state, request, outgoing, legacy)
            if run != loop.run_id or not admitted:
                raise OrcaError("the loop no longer owns this reviewer start")
        if replay:
            key = worker_start_key(worker_request(loop.accounts, request))
            loop.accounts.reservations(seats.blocked_attempt, key, None, seat.host, None, UNRESOLVED_DISPATCH, None)

    try:
        session = actions.launch_worker(
            orca, loop.accounts, loop.machine, seat, run=run, worktree=state.worktree,
            excluded_models=excluded, brief=brief, title=f"#{issue} reviewer", request=request,
            occupant=occupant, replacement_locked=True, before_reserve=admit,
        )
    except OrcaError as error:
        if (error.refused or isinstance(error, actions.AccountHeld)) and not replay:
            release(project, issue, request, settled=True)
        raise
    finally:
        release(project, issue, request)
    return bind_review(loop, project, state, session, dead, request, run, recovering=recovering)


def bind_review(loop, project, state, session, dead, request, run, *, recovering):
    repo, issue = state.key
    orca = loop.orcas[session.host]
    ticket = read_ticket(decision_issue(loop.tracking, repo, issue), loop.machine["tiers"])
    with advisor_lock(repo, issue):
        with open_project(project.database, accounts=loop.machine["accounts"]) as store:
            fallback = session.route.split("/")[1] in author_models(state)
            intent = saved_intent(loop.accounts, request)
            ready = (intent and same_seat(loop, project, state, intent) and reviewable(store, state, dead, *ticket, project.ui_review)
                     and rounds.current_head(store, state)
                     and not (recovering and exited(orca, session.dispatch, session.terminal)))
            owned = ready and (
                store.replace_review_lease(state, dead.session, session, request, fallback=fallback) if dead else
                store.open_review_lease(state, session, request, fallback=fallback, legacy=observed(loop, state),
                                        managed=session.route.startswith(actions.MANAGED_LEASE_ROUTES)))
    if owned:
        publish_loop_reviewer(loop, project, state, session, run)
        return "started"
    stop_start(loop, project, session.host, issue, request, session.dispatch, session.terminal)
    return "waiting: reviewer binding no longer valid"


def publish_reviewer(orca, accounts, session, environment, run):
    publish_environment(orca, accounts, session, environment, run=run if launched(session.dispatch) else None)
    note_brief(accounts, session.terminal, session.dispatch, sent=True)


def publish_loop_reviewer(loop, project, state, session, run):
    remote = session.host != loop.local_host
    environment = lease_environment(*state.key, "reviewer", project.database,
                                    remote_worktree=state.worktree if remote else None,
                                    tracking_url=loop.tracking.url if remote else None)
    publish_reviewer(loop.orcas[session.host], loop.accounts, session, environment, run)


def reviewer_published(loop, session):
    brief = loop.accounts.check_state(f"worker_brief:{session.terminal}")["result"] or {}
    return brief.get("dispatch") == session.dispatch and brief.get("sent")


def retry_publication(loop, project, lease):
    with replacement_lock(project.database, lease.issue, "reviewer"):
        with open_project(project.database) as store:
            attempt = store.review_attempt(lease.issue)
            state = store.ticket_round(project.repository, lease.issue)
            if not (attempt and attempt.phase == "bound" and attempt.dispatch == lease.session.dispatch and state
                    and store.match_dead_review(state, lease.session)):
                return
        if not reviewer_published(loop, lease.session):
            intent = saved_intent(loop.accounts, attempt.request) or {}
            publish_loop_reviewer(loop, project, state, lease.session, intent.get("run", loop.run_id))


def observed(loop, state):
    comments = decision_issue(loop.tracking, *state.key).get("comments") or []
    return legacy_verdicts(trusted(comments), state.head_sha)


def reconcile_start(loop, project, issue):
    occupant = (project.database, issue, "reviewer")
    with replacement_lock(*occupant):
        with open_project(project.database) as store:
            state = store.ticket_round(project.repository, issue)
        if state and state.state == "reviewing":
            held = recover_review(loop, project, state, occupant)
            return None if held == CLEAR else held
        return reconcile_attempt(loop, project, issue, occupant)


def reconcile_attempt(loop, project, issue, occupant):
    with open_project(project.database) as store:
        attempt = store.review_attempt(issue)
        if not attempt or attempt.phase != "starting":
            return
        state = store.ticket_round(project.repository, issue)
        leases = [lease for lease in store.list_leases() if lease.issue == issue]
    request = attempt.request
    issued = worker_request(loop.accounts, request)
    key = worker_start_key(issued)
    saved = loop.accounts.check_state(key)["result"]
    if not saved:
        release(project, issue, request, settled=True)
        return
    if not attempt.expected and not attempt.dispatch and not leases and state and state.state == "ci_green":
        worker = loop.accounts.reservations(seats.replacement_worker, key)
        if worker and worker["exited_at"] is not None:
            if note_worker_refusal(loop.accounts, request, issued, dispatch=worker["dispatch"]):
                release(project, issue, request, settled=True)
            return
    host = saved["host"]
    if host in loop._down() or (orca := loop.orcas.get(host)) is None:
        return
    if attempt.dispatch:
        terminal = loop.accounts.reservations(seats.custody, attempt.dispatch).get("terminal")
        if terminal:
            stop_start(loop, project, host, issue, request, attempt.dispatch, terminal)
        return

    dead = next((lease for lease in leases if lease.session.dispatch == attempt.expected), None)
    eligible = (state and not state.blocked and state.state in ("ci_green", "reviewing")
                and state.head_sha == attempt.sha and request == rounds.request_key(state, attempt.expected)
                and (not attempt.expected or dead) and same_seat(loop, project, state, saved))
    if eligible:
        fresh = decision_issue(loop.tracking, project.repository, issue)
        ticket = read_ticket(fresh, loop.machine["tiers"])
        with open_project(project.database) as store:
            eligible = (not has_verdict(store, state, fresh) and reviewable(store, state, dead, *ticket, project.ui_review)
                        and rounds.current_head(store, state))
    quiet = dead is None and host in quiet_hosts(loop, loop.clock())
    if eligible and not quiet:
        if not leases or dead:
            seat = actions.saved_seat(loop.accounts, request)
            return start_review(loop, project, seat, state, dead, occupant, recovering=True)
        return
    with open_project(project.database) as store:
        worktree = state.worktree if state else store.released_worktree(issue, host)
    result = recover_start(orca, loop.accounts, request, issued, saved, worktree,
                           f"#{issue} reviewer", quiet=quiet)
    if result.status == "uncertain":
        return "waiting: host quiet for a custody grant" if quiet else "waiting: reviewer launch unconfirmed"
    if result.status == "gone":
        release(project, issue, request, settled=True)
        return
    recovered = result.worker
    dispatch, terminal = recovered["dispatch"], recovered["terminal"]
    if eligible:
        if leases:
            return
        agent = saved["route"].split("/")[0]
        if recovered_account(orca, agent, saved["orca_account"], recovered) != saved["orca_account"]:
            return
        with open_project(project.database) as store:
            store.record_owned(issue, "terminal", host, terminal, dispatch)
    loop.accounts.reservations(seats.note_dispatch, key, dispatch, terminal=terminal, host=host,
                               worktree=worktree, pane=recovered.get("pane"),
                               execution_host=recovered.get("execution_host") or saved.get("execution_host"))
    if eligible:
        session = LeaseSession(dispatch, terminal, host, saved["account"], saved["route"], saved["tier"])
        return bind_review(loop, project, state, session, None, request, saved["run"], recovering=True)
    stop_start(loop, project, host, issue, request, dispatch, terminal)


def settle_verdicts(loop, project, leases, states, pending, fresh_reviews, seats, tickets):
    waits = []
    rounds.watch_pending(loop, project, pending)
    down = loop._down()
    ci = {state.issue for state in pending if state.state == "ci_pending"
          and state.host in loop.orcas and state.host not in down}
    leased = {lease.issue for lease in leases}
    with open_project(project.database) as store:
        starting = dict(store.starting_reviews(project.repository))
    for issue, attempt in starting.items():
        if issue in fresh_reviews and states[issue].state in SETTLING:
            continue
        loop.jobs.submit((project.repository, "review", issue, "reviewer", attempt),
                         partial(reconcile_start, loop, project, issue))
    for state in states.values():
        if state.state == "ci_green" and state.issue not in fresh_reviews:
            reason = skipped_review(state, tickets.get(state.issue), leased)
            waits.append({"repository": project.repository, "issue": state.issue, "role": "reviewer",
                          "kind": "review", "tier": state.tier, "attempt": state.fix_rounds, "state": f"waiting: {reason}"})
        if state.state not in PUBLISHING or state.issue in leased:
            continue
        record, dispatch = fresh_reviews.get(state.issue, (None, None))
        recovering = state.issue in starting and state.state in SETTLING and dispatch is not None
        key = (project.repository, "verdict", state.issue, "reviewer", state.head_sha)
        queued = loop.jobs.submit(key, partial(advance_unleased, loop, project, state, state.issue in ci,
                                               dispatch, seats, recovering), report=record, retry=recovering,
                                  backoff=record if recovering else None, log=loop.log)
        if not queued and record and state.state == "ci_green" and loop.jobs.state(key) == "running":
            waits.append({**record, "state": "waiting: reviewer reconciliation in progress"})
    for lease in leases:
        if (lease.role == "reviewer" and lease.stage == "Reviewing" and lease.session.host in loop.orcas
                and lease.session.host not in down and not reviewer_published(loop, lease.session)):
            loop.jobs.submit((project.repository, "review binding", lease.issue, lease.session.dispatch),
                             partial(retry_publication, loop, project, lease))
        if lease.role == "reviewer" and lease.stage == VERDICT_STAGE:
            report = {"repository": project.repository, "issue": lease.issue, "role": lease.role,
                      "kind": "verdict stop", "tier": lease.session.tier, "attempt": 1}
            loop.jobs.submit((project.repository, "verdict stop", lease.issue, "reviewer", lease.session.dispatch),
                             partial(finish, loop, project, lease, report), report=report, retry=True)
    return waits


def advance_unleased(loop, project, state, watch_ci, dispatch, seats, recovering=False):
    if recovering:
        key = (state.repository, "review", state.issue, "reviewer", state.fix_rounds)
        if loop.jobs.state(key) == "idle" and (result := reconcile_start(loop, project, state.issue)):
            return result
    outcome = rounds.reconcile_round(loop, project, state, watch_ci)
    if dispatch is None:
        return
    review = state and state.state == "ci_green"
    if outcome not in ("none", "conflict"):
        if review and outcome != "settled":
            return f"waiting: verdict reconciliation {outcome or 'incomplete'}"
        return
    with loop._seat_lock:
        if loop._seats is not seats:
            return "waiting: seat snapshot expired" if review else None
        with open_project(project.database) as store:
            if outcome == "none" and not store.match_unleased_round(state):
                return "waiting: round or lease changed" if review else None
        result = dispatch()
        if review and result == "running":
            return f"waiting: {START_IN_PROGRESS}"
        if review and result == "waiting":
            error = loop.jobs.error((state.repository, "review", state.issue, "reviewer", state.fix_rounds))
            if error:
                name, _, message = error.partition(": ")
                return f"waiting: {name}: {safe_job_message(message)}"
            return "waiting: reviewer retry pending"
        return result


def finish(loop, project, lease, report=None):
    session = lease.session
    with open_project(project.database) as store:
        if store.answer_pending(lease.issue, "reviewer"):
            return
        state = store.ticket_round(project.repository, lease.issue)
    if state is None:
        return
    if not loop.accounts.reservations(seats.verified_exit, session.dispatch, session.host, session.terminal):
        orca = loop.orcas.get(session.host)
        if orca is None or session.host in loop._down():
            return "waiting: host down"
        if not stop_reviewer(orca, loop.accounts, session.dispatch, session.terminal, host=session.host,
                             owner=(project.database, lease.issue, "reviewer"), local_host=loop.local_host):
            return "waiting: reviewer exit unconfirmed"
    with replacement_lock(project.database, lease.issue, "reviewer"):
        return settlement.finish_review(loop, project.database, state, lease, report)
