"""Expire parked terminals and resume eligible sessions with the next round's brief."""

import json
from functools import partial
from pathlib import Path

from fleet.loop.run.ownership import guarded_close
from fleet.accounts.pick import LEASE_DEAD_AGE, account_route, seat_blocker
from fleet.config.machine import DEFAULT_PARK_MINUTES
from fleet.loop.decide import held_or_nonwork
from fleet.loop.issue import decision_issue
from fleet.loop.run import gate_round, ladder, rounds
from fleet.loop.run.advisor import advisor_lock
from fleet.loop.run.briefs import round_brief
from fleet.loop.run.conflicts import conflict_notes, conflict_round
from fleet.loop.run.custody import GONE
from fleet.loop.run.gates import gate_round_notes, is_gate_round, queued_gate
from fleet.loop.run.harness import account_key
from fleet.loop.run.inputs import TrackingError, read_ticket
from fleet.loop.run.settlement import fresh_head
from fleet.orca import OrcaError
from fleet.orca.failure import TERMINAL_GONE
from fleet.orca.harness import read_harness
from fleet.store import open_project
from fleet.store.parked import HANDOFF_TOKENS, seat_while
from fleet.store.tickets import moved


def age(parked, now):
    return max(0, int(now - parked.parked_at))


def expired(machine, parked, now):
    agent = parked.session.route.split("/")[0]
    windows = machine.get("park_minutes", DEFAULT_PARK_MINUTES)
    return age(parked, now) >= 60 * windows.get(agent, 0)


def owns_round(store, state):
    parked = store.parked_coder(state.issue)
    return parked is not None and parked.session.dispatch == state.dispatch


def close(store, orca, parked, *, database, accounts):
    if not parked.closed:
        guarded_close(orca, parked.session.terminal, dispatch=parked.session.dispatch, host=parked.session.host,
                      accounts=accounts, owner=(database, parked.issue, "coder"))
        store.mark_parked_closed(parked)


def maintain(loop, project, parked_coders, states, now):
    down = loop._down()
    for issue, parked in parked_coders.items():
        host = parked.session.host
        if host not in project.hosts or host not in loop.orcas or host in down:
            continue
        state = states.get(issue)
        if not parked.closed and parked.wake_request and state and state.state == "coding":
            key = (project.repository, "wake delivery", issue, parked.wake_request)
            report = {"repository": project.repository, "issue": issue, "role": "coder", "kind": "wake",
                      "attempt": state.ci_rounds or state.fix_rounds, "tier": parked.session.tier}
            loop.jobs.submit(key, partial(deliver, loop, project, parked), report=report, retry=True)
        elif state is None or not parked.closed and expired(loop.machine, parked, now):
            key = (project.repository, "expire parked coder", issue)
            loop.jobs.submit(key, partial(expire, loop, project, parked))


def expire(loop, project, parked):
    with advisor_lock(project.repository, parked.issue), open_project(project.database) as store:
        if store.parked_coder(parked.issue) != parked:
            return
        state = store.ticket_round(project.repository, parked.issue)
        if not parked.closed and parked.wake_request and state and state.state == "coding":
            return
        close(store, loop.orcas[parked.session.host], parked, database=project.database, accounts=loop.accounts)
        if state is None:
            store.forget_parked_coder(parked)


def ineligible(loop, parked):
    if expired(loop.machine, parked, loop.clock()):
        return "parking window elapsed"
    if parked.context_tokens is None or parked.context_tokens >= HANDOFF_TOKENS:
        return "context usage unavailable or at the handoff limit"
    session = parked.session
    key = account_key(session)
    config = loop.machine["accounts"].get(key.account)
    rule = loop.machine["limits"].get(key.account, {})
    if not config or config.get("agent") != key.agent or key.host not in config.get("hosts", ()):
        return "account no longer configured for the parked session"
    if account_route(session.route, rule) != session.route:
        return "account route changed"
    try:
        status = loop.orcas[session.host].worker_state(session.dispatch, terminal=session.terminal)
    except OrcaError as error:
        if error.code in GONE | TERMINAL_GONE:
            return "parked terminal is gone"
        raise
    if read_harness(status, loop.clock())["liveness"] != "live":
        return "parked terminal is not live"
    return None


def wake_or_close(loop, project, state, request, current_head, *, managed):
    repo, issue = state.key
    with advisor_lock(repo, issue), open_project(project.database, accounts=loop.machine["accounts"]) as store:
        parked = store.parked_coder(issue)
        if parked is None:
            return None
        if not store.match_unleased_round(state) or not current_head(store, state):
            return "ticket changed"
        if parked.closed:
            return None
        reason = "tier changed" if parked.session.tier != state.tier else ineligible(loop, parked)
        if reason is None:
            reason = admit(loop, project, store, state, parked, request, managed=managed)
        if reason is not None:
            close(store, loop.orcas[parked.session.host], parked, database=project.database, accounts=loop.accounts)
            return None
        return "waking"


def admit(loop, project, store, state, parked, request, *, managed):
    session, now = parked.session, loop.clock()
    slot = (str(Path(project.database).resolve()), parked.issue, "coder")
    key = f"{request}:wake"
    return seat_while(
        loop.accounts, key, account_key(session), session.route, now=now, slot=slot,
        accounts=loop.machine["accounts"], lifetime=LEASE_DEAD_AGE,
        decide=lambda usage, occupied: seat_blocker(usage, session.route, occupied, loop.machine["limits"], now),
        bind=partial(bind_round, store, state, partial(store.begin_parked_wake, state, parked, key, managed=managed)),
    )


def issued_wake(orca, parked):
    status = orca.mail_receipt(parked.wake_request)
    if status.get("state") == "absent":
        return "absent"
    receipt = status.get("receipt") or {}
    return "delivered" if (receipt.get("message") or {}).get("id") or receipt.get("messageId") else "pending"


def finish_issued_wake(loop, store, parked, issued):
    if issued != "delivered":
        raise OrcaError("waiting for the wake delivery receipt")
    store.finish_parked_wake(parked)
    return f"woke after {age(parked, loop.clock())} seconds parked"


def deliver(loop, project, parked):
    repo, issue = project.repository, parked.issue
    with advisor_lock(repo, issue), open_project(project.database) as store:
        if store.parked_coder(issue) != parked:
            return
        session = parked.session
        orca = loop.orcas[session.host]
        close_session = partial(guarded_close, orca, session.terminal, dispatch=session.dispatch, host=session.host,
                                accounts=loop.accounts, owner=(project.database, issue, "coder"))
        current = next((lease.session for lease in store.list_leases() if lease.issue == issue and lease.role == "coder"), None)
        if current is None or current.worker_identity != session.worker_identity:
            if current is None or (current.host, current.terminal) != (session.host, session.terminal):
                close_session()
            store.finish_parked_wake(parked, cancelled=True)
            return "wake cancelled: former lease no longer owns the round"
        if expired(loop.machine, parked, loop.clock()):
            if (issued := issued_wake(orca, parked)) == "absent":
                close_session()
                store.finish_parked_wake(parked, cancelled=True)
                return "wake cancelled: parking window elapsed"
            return finish_issued_wake(loop, store, parked, issued)
        state = store.ticket_round(repo, issue)
        row = decision_issue(loop.tracking, repo, issue)
        ticket, info = read_ticket(row, loop.machine["tiers"])
        if not ticket.open or held_or_nonwork(ticket) or ticket.open_blockers or state.branch != info.branch:
            return
        head = fresh_head(repo, state.branch)
        if head is None:
            raise TrackingError(f"no fresh head for {state.branch}")
        if head != state.head_sha:
            store.hold_round(state, moved(state, head))
            close_session()
            store.finish_parked_wake(parked, cancelled=True)
            return "wake cancelled: task branch moved"
        if is_gate_round(state):
            ready = gate_round.ready(loop, state, info.gate, row)
            if not ready or gate_round.renamed(state, info.gate):
                if (issued := issued_wake(orca, parked)) != "absent":
                    return finish_issued_wake(loop, store, parked, issued)
                if not ready:
                    close_session()
                    store.finish_parked_wake(parked, cancelled=True)
                    return "wake cancelled: the gate round is no longer needed"
                if (state := replace_gate(store, state, info.gate, count=1)) is None:
                    return
        if conflict_round(state):
            if (issued := issued_wake(orca, parked)) != "absent":
                return finish_issued_wake(loop, store, parked, issued)
            notes = conflict_notes(loop, project, state)
            if notes is None or (state := store.refresh_round_notes(state, notes)) is None:
                close_session()
                store.finish_parked_wake(parked, cancelled=True, retire=notes is None)
                return "wake cancelled: the conflict no longer needs a coder"
        brief = round_brief(orca, project, info, state, remote=session.host != loop.local_host, resumed=True)
        try:
            orca.send_mail(to=session.terminal, kind="handoff", subject=f"Resume #{issue}", body=brief,
                           request=parked.wake_request)
        except OrcaError as error:
            if error.code not in GONE | TERMINAL_GONE:
                raise
            close_session()
            store.finish_parked_wake(parked, cancelled=True)
            return "wake cancelled: terminal gone"
        store.finish_parked_wake(parked)
    return f"woke after {age(parked, loop.clock())} seconds parked"


def attempts(state):
    count = queued_gate(state).get("attempts", 0)
    return count if type(count) is int and count >= 0 else 0


def bind_round(store, state, bind):
    record = queued_gate(state) if state.state == "landing_retry" and is_gate_round(state) else {}
    if not record:
        return bind()
    with store._transaction(immediate=True):
        new_admission = store.match_unleased_round(state)
        bound = bind()
        if bound and new_admission:
            current = store.ticket_round(*state.key)
            record["attempts"] = attempts(state) + 1
            store.refresh_gate_round(current, current.notes, json.dumps(record))
        return bound


def replace_gate(store, state, gate, *, count):
    record = queued_gate(state) | {"gate": gate, "attempts": count}
    return store.refresh_gate_round(state, gate_round_notes(state, gate), json.dumps(record))


def prepare_dispatch(loop, store, state, gate, row):
    if not gate_round.renamed(state, gate):
        return gate_round.prepare_dispatch(loop, store, state, gate, row)
    if gate_round.ready(loop, state, gate, row):
        return replace_gate(store, state, gate, count=0)
    store.settle_landing(state, "landing")
    return None


def retry_action(state):
    if is_gate_round(state):
        count = attempts(state)
        if count >= rounds.ROUND_LIMIT:
            return f"stuck: {count} gate rounds", "landing-gate", True
        return None, None, False
    if state.ci_rounds >= rounds.ROUND_LIMIT:
        landing_retry = state.state == "landing_retry"
        label = "CI or landing" if landing_retry else "red CI"
        condition = "landing-round" if landing_retry else "ci-round"
        return f"stuck: {state.ci_rounds} {label} rounds", condition, True
    return None, None, False


def pending_round(state):
    if is_gate_round(state):
        return revalidate_exhausted_gate
    return partial(ladder.climb, rounds.reset_ci_rounds)


def revalidate_exhausted_gate(loop, project, state):
    if not is_gate_round(state) or attempts(state) < rounds.ROUND_LIMIT:
        return
    repo, issue = state.key
    row = decision_issue(loop.tracking, repo, issue)
    ticket, info = read_ticket(row, loop.machine["tiers"])
    if not ticket.open or held_or_nonwork(ticket) or ticket.open_blockers or info.branch != state.branch:
        return
    with open_project(project.database) as store:
        if not store.match_unleased_round(state) or not rounds.current_head(store, state):
            return
        prepare_dispatch(loop, store, state, info.gate, row)
