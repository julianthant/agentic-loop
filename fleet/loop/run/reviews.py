from functools import partial

from fleet.accounts.pick import pick_seat
from fleet.config.machine import orca_account
from fleet.loop.decide import held_or_nonwork
from fleet.loop.escalation import trusted
from fleet.loop.issue import decision_issue
from fleet.loop.run import actions, rounds, settlement
from fleet.loop.run.advisor import advisor_lock
from fleet.loop.run.briefs import reviewer_brief
from fleet.loop.run.custody import (LAUNCH_HOLD_SECONDS, exited, gone, note_brief, note_worker_refusal, quiet_hosts,
                                    recover_start, recovered_account, replacement_lock, saved_intent, stop_confirmed,
                                    stop_reserved_worker, worker_request, worker_start_key)
from fleet.loop.run.inputs import read_ticket
from fleet.loop.run.log import safe_job_message
from fleet.loop.run.seating import seatable
from fleet.orca import OrcaError
from fleet.orca.launch import launched
from fleet.orca.worker_environment import lease_environment, publish_environment
from fleet.store import LeaseSession, open_project, seats
from fleet.store.authors import write_head_author
from fleet.store.tickets import PUBLISHING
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
                and rounds.current_head(store, state):
            store.clear_review(state)


def start(loop, project, info, seat, action, state, dead=None):
    occupant = (project.database, state.issue, "reviewer")
    try:
        with replacement_lock(*occupant, blocking=False):
            return start_review(loop, project, seat, state, dead, occupant)
    except BlockingIOError:
        return f"waiting: {START_IN_PROGRESS}"


def reviewable(store, state, dead, ticket, info):
    return (ticket.open and not ticket.open_blockers and info.kind.casefold() != "ui"
            and info.branch == state.branch
            and (not held_or_nonwork(ticket) or dead and store.recoverable_hold(state.issue)
                 and not held_or_nonwork(ticket, frozenset({state.issue}))))


def same_seat(loop, project, state, intent):
    host, account = intent["host"], intent["account"]
    configured = loop.machine["accounts"].get(account, {})
    return (host in project.hosts and host in configured.get("hosts", ())
            and intent["route"].split("/")[0] == configured.get("agent")
            and intent["orca_account"] == orca_account(loop.machine, account)
            and (intent["run"], host, intent["tier"]) == (loop.run_id, state.host, state.tier))


def start_review(loop, project, seat, state, dead, occupant, *, recovering=None):
    repo, issue = state.key
    run = loop.run_id
    ticket = read_ticket(decision_issue(loop.tracking, repo, issue), loop.machine["tiers"])
    with open_project(project.database) as store:
        attempt = store.review_attempt(issue)
        if recovering and attempt != recovering:
            return
        if not recovering and attempt and attempt.phase == "starting":
            return f"waiting: {START_IN_PROGRESS}"
        if not reviewable(store, state, dead, *ticket):
            return "waiting: ticket no longer reviewable"
        if not (store.match_dead_review(state, dead.session) if dead else store.match_unleased_round(state)):
            return "waiting: round or lease changed"
        if not rounds.current_head(store, state):
            return "waiting: branch head moved"
    if dead and not recovering and not stop_confirmed(
            loop.orcas[dead.session.host], loop.accounts, dead.session.dispatch, dead.session.terminal, owner=occupant):
        raise OrcaError("waiting for the dead reviewer to stop")
    orca = loop.orcas[seat.host]
    excluded = author_models(state)
    brief = reviewer_brief(repo, issue, state.head_sha) + "\n" + WAIT_FOR_LEASE
    outgoing = dead and dead.session
    missing = recovering and dead is None and state.state == "reviewing"
    request = attempt.request if missing else rounds.request_key(state, outgoing and outgoing.dispatch)
    if not missing:
        with open_project(project.database) as store:
            if not store.claim_loop_review(state, request, outgoing):
                return "waiting: reviewer claim unavailable"

    def admit():
        if dead is None and seat.host in quiet_hosts(loop, loop.clock()):
            raise OrcaError("host quiet for a custody grant")
        legacy = () if dead else observed(loop, state)
        with open_project(project.database) as store:
            if missing:
                admitted = (store.review_attempt(issue) == attempt and store.match_unleased_round(state)
                            and not store.verdict_blocks_review(state, legacy))
            else:
                admitted = run == loop.run_id and store.admit_loop_review(state, request, outgoing, legacy)
            if run != loop.run_id or not admitted:
                raise OrcaError("the loop no longer owns this reviewer start")

    try:
        session = actions.launch_worker(
            orca, loop.accounts, loop.machine, seat, run=run, worktree=state.worktree,
            excluded_models=excluded, brief=brief, title=f"#{issue} reviewer", request=request,
            occupant=occupant, replacement_locked=True, before_reserve=admit,
        )
    except OrcaError as error:
        if error.refused or isinstance(error, actions.AccountHeld):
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
            ready = (intent and same_seat(loop, project, state, intent) and reviewable(store, state, dead, *ticket)
                     and rounds.current_head(store, state)
                     and not (recovering and exited(orca, session.dispatch, session.terminal)))
            owned = ready and (
                store.replace_review_lease(state, dead.session, session, request, fallback=fallback) if dead else
                bind_unleased(store, state, session, request, fallback, observed(loop, state)))
    if owned:
        if not dead and state.state == "reviewing":
            key = worker_start_key(worker_request(loop.accounts, request))
            loop.accounts.reservations(seats.blocked_attempt, key, session.dispatch, session.host, session.terminal,
                                       "unresolved launch dispatch", None)
        publish_loop_reviewer(loop, project, state, session, run)
        return "started"
    stop_start(loop, project, orca, issue, request, session.dispatch, session.terminal)
    return "waiting: reviewer binding no longer valid"


def bind_unleased(store, state, session, request, fallback, legacy):
    managed = session.route.startswith(actions.MANAGED_LEASE_ROUTES)
    if state.state != "reviewing":
        return store.open_review_lease(state, session, request, fallback=fallback, legacy=legacy, managed=managed)
    with store.question_admission():
        if (not store.match_unleased_round(state) or store.verdict_blocks_review(state, legacy)
                or not store.bind_attempt(state.issue, request, state.head_sha, session.dispatch)):
            return False
        if state.coder_route:
            write_head_author(store, state.issue, state.head_sha, state.coder_route)
        store.open_lease(state.issue, "reviewer", repository=state.repository, stage="Reviewing", session=session,
                         commit=state.head_sha, managed=managed, same_model_fallback=fallback,
                         log=("reviewer_started", state.head_sha[:7]))
        return True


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


def release(project, issue, request, *, settled=False):
    with open_project(project.database) as store:
        store.release_attempt(issue, request, settled=settled)
        if settled:
            store.cancel_replacement(request)


def stop_start(loop, project, orca, issue, request, dispatch, terminal):
    with open_project(project.database) as store:
        if not store.stop_attempt(issue, request, dispatch):
            return
    if stop_reserved_worker(orca, loop.accounts, request, dispatch, terminal):
        release(project, issue, request, settled=True)


def reconcile_start(loop, project, issue):
    occupant = (project.database, issue, "reviewer")
    with replacement_lock(*occupant):
        try:
            return reconcile_attempt(loop, project, issue, occupant)
        finally:
            update_review_hold(loop, project, issue)


def update_review_hold(loop, project, issue):
    hold = (project.repository, issue, "reviewer")
    with open_project(project.database) as store:
        attempt = store.review_attempt(issue)
    if attempt and attempt.phase == "starting" and attempt.expected and not attempt.dispatch:
        saved = saved_intent(loop.accounts, attempt.request)
        if saved and loop.clock() - saved["checked_at"] >= LAUNCH_HOLD_SECONDS:
            loop.launch_holds[hold] = {
                "repository": project.repository, "issue": issue, "tier": saved["tier"],
                "condition": "review-start", "at": saved["checked_at"] + LAUNCH_HOLD_SECONDS,
                "reason": f"reviewer replacement is unresolved for request {attempt.request}"}
            return
    loop.launch_holds.pop(hold, None)


def incumbent_gone(loop, host, dispatch, terminal):
    known = loop.accounts.reservations(seats.stop_evidence, dispatch, host, terminal)
    terminal = terminal or known.get("terminal")
    return terminal and (loop.accounts.reservations(seats.verified_exit, dispatch, host, terminal)
                         or gone(loop.orcas[host], dispatch, known | {"terminal": terminal}))


def reconcile_attempt(loop, project, issue, occupant):
    with open_project(project.database) as store:
        attempt = store.review_attempt(issue)
        if not attempt or attempt.phase != "starting":
            return
        state = store.ticket_round(project.repository, issue)
        leases = [lease for lease in store.list_leases() if lease.issue == issue]
        answered = (issue, "reviewer") in store.answered_leases()
    request = attempt.request
    issued = worker_request(loop.accounts, request)
    key = worker_start_key(issued)
    saved = loop.accounts.check_state(key)["result"]
    if not saved:
        return release(project, issue, request, settled=True)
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
            stop_start(loop, project, orca, issue, request, attempt.dispatch, terminal)
        return

    dead = next((lease for lease in leases if lease.session.dispatch == attempt.expected), None)
    replacement = state and state.state == "reviewing" and state.head_sha == attempt.sha and attempt.expected
    if replacement:
        now = loop.clock()
        if now - saved["checked_at"] < LAUNCH_HOLD_SECONDS:
            return
        if leases and (not dead or dead.session.host != host or not rounds.dead_reviewer(state, leases, now, answered)):
            return
        if not incumbent_gone(loop, host, attempt.expected, dead and dead.session.terminal):
            return
    eligible = (state and not state.blocked and state.head_sha == attempt.sha
                and (replacement or state.state == "ci_green" and not attempt.expected)
                and request == rounds.request_key(state, attempt.expected) and same_seat(loop, project, state, saved))
    if eligible:
        fresh = decision_issue(loop.tracking, project.repository, issue)
        ticket = read_ticket(fresh, loop.machine["tiers"])
        with open_project(project.database) as store:
            delivering = dead and dead.stage == VERDICT_STAGE and (issue, "reviewer") in store.answered_leases()
            eligible = ((delivering or not has_verdict(store, state, fresh))
                        and reviewable(store, state, dead, *ticket) and rounds.current_head(store, state))
    quiet = dead is None and host in quiet_hosts(loop, loop.clock())
    if eligible and not quiet:
        if not leases or dead:
            seat = actions.saved_seat(loop.accounts, request)
            return start_review(loop, project, seat, state, dead, occupant, recovering=attempt)
        return
    result = recover_start(orca, loop.accounts, request, issued, saved, state and state.worktree,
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
                               worktree=state and state.worktree, pane=recovered.get("pane"),
                               execution_host=recovered.get("execution_host") or saved.get("execution_host"))
    if eligible:
        session = LeaseSession(dispatch, terminal, host, saved["account"], saved["route"], saved["tier"])
        return bind_review(loop, project, state, session, None, request, saved["run"], recovering=True)
    stop_start(loop, project, orca, issue, request, dispatch, terminal)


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
        if issue in fresh_reviews and states[issue].state == "ci_green":
            continue
        kind = "review recovery" if issue in leased else "review"
        loop.jobs.submit((project.repository, kind, issue, "reviewer", attempt),
                         partial(reconcile_start, loop, project, issue))
    for state in states.values():
        if state.state == "ci_green" and state.issue not in fresh_reviews:
            reason = skipped_review(state, tickets.get(state.issue), leased)
            waits.append({"repository": project.repository, "issue": state.issue, "role": "reviewer",
                          "kind": "review", "tier": state.tier, "attempt": state.fix_rounds, "state": f"waiting: {reason}"})
        if state.state not in PUBLISHING or state.issue in leased:
            continue
        record, dispatch = fresh_reviews.get(state.issue, (None, None))
        recovering = state.issue in starting and state.state == "ci_green" and dispatch is not None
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
                      "kind": "verdict stop", "tier": lease.session.tier}
            loop.jobs.submit((project.repository, "verdict stop", lease.issue, "reviewer", lease.session.dispatch),
                             partial(finish, loop, project, lease), report=report, retry=True)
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


def finish(loop, project, lease):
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
        if not stop_confirmed(orca, loop.accounts, session.dispatch, session.terminal,
                              owner=(project.database, lease.issue, "reviewer")):
            return "waiting: reviewer exit unconfirmed"
    with replacement_lock(project.database, lease.issue, "reviewer"):
        return settlement.reconcile(loop.tracking, project.database, state, loop.clock(), session=session, sha=lease.commit)
