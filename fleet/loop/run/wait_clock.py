from functools import partial

from fleet.config.machine import DEFAULT_WAIT_MINUTES
from fleet.loop.decide import held_or_nonwork
from fleet.loop.decide.wait_clock import Question, Waiting, settle_reason, wait_wake, wake_text
from fleet.loop.mail.settle import settle
from fleet.loop.run._dependency_wait import PERSON_STEP
from fleet.orca import OrcaError
from fleet.store import DecisionsStore, StoreError, custody, open_project, wait_clock
from fleet.store.accounts import AccountsStoreError


def check(loop, project, rows, tickets, states, leases, now):
    minutes = loop.machine.get("wait_minutes", DEFAULT_WAIT_MINUTES)
    coders = [lease for lease in leases if lease.role == "coder" and not lease.exited
              and lease.session.host in loop.orcas and lease.session.host not in loop._down()
              and (ticket := tickets.get(lease.issue)) and ticket.open and not held_or_nonwork(ticket)]
    if not minutes or not coders:
        return
    cards = {row["number"]: row for row in rows}
    try:
        mail = DecisionsStore(loop.accounts.path)
        listed = mail.list_decisions()
        replied = {thread for message in mail.journaled()
                   if (thread := message.get("thread_id")) and thread != message.get("id")}
        with open_project(project.database, clock=loop.clock) as store:
            asked = wait_clock.open_questions(store)
            saved = {lease.issue: store.backstop(lease.issue, lease.session.tier).get("wait") or {} for lease in coders}
            queued = {lease.issue for lease in coders if custody.parked(store, lease.issue, exited=False)}
    except (StoreError, AccountsStoreError) as error:
        loop.log(f"fleet loop: {project.repository}: wait clock: {error}")
        return
    for lease in coders:
        issue = lease.issue
        mine = _listed(listed, lease)
        if any(decision.answer is not None or decision.forward_id and decision.forward_id in replied
               for decision in mine):
            continue
        waiting = _waiting(lease, _waits(cards.get(issue) or {}, states.get(issue)), mine, asked.get(issue, {}),
                           saved[issue], issue in queued)
        if wake := wait_wake(waiting, now, minutes):
            loop.jobs.submit((project.repository, "wait clock", issue), partial(_send, loop, project, lease, wake, minutes))


def _listed(decisions, lease):
    dispatch, terminal = lease.session.dispatch, lease.session.terminal
    return [decision for decision in decisions
            if decision.kind == "question" and decision.sender in (dispatch, f"dispatch:{dispatch}", terminal)]


def _waits(row, state):
    step = ((row.get("card") or {}).get("step") or {}).get("text")
    blocked = state.blocked if state is not None and state.state == "coding" else None
    texts = [text.replace("`", " ").strip() for text in (blocked, step) if text]
    return [text for text in texts if text.casefold().startswith("waiting on:")]


def _waiting(lease, waits, mine, asked, saved, queued):
    operator = next((text for text in waits if PERSON_STEP.match(text)), None)
    questions = {question: Question(question, at) for question, at in asked.items()}
    for decision in mine:
        known = questions.get(decision.message_id)
        at = min(decision.received_at, known.asked_at) if known else decision.received_at
        questions[decision.message_id] = Question(decision.message_id, at, f"{decision.subject}\n{decision.body}")
    recorded = (saved.get("reason"), saved.get("owner"), saved.get("park")) == (
        operator, list(lease.session.worker_identity), lease.park_id)
    return Waiting(lease, tuple(questions.values()), operator, saved.get("since") if recorded else None,
                   queued or any(not PERSON_STEP.match(text) for text in waits))


def _send(loop, project, lease, wake, minutes):
    repo, issue = project.repository, lease.issue
    host, terminal, dispatch = lease.session.worker_identity
    mail, reason = DecisionsStore(loop.accounts.path), settle_reason(minutes)
    try:
        with open_project(project.database, clock=loop.clock) as store:
            if not any(row.session == lease.session and not row.exited for row in store.list_leases()
                       if (row.issue, row.role) == (issue, "coder")):
                return
        listed = [decision for decision in mail.list_decisions() if decision.message_id in wake.questions]
        if any(decision.answer is not None for decision in listed):
            return
        loop.orcas[host].send_mail(
            to=terminal, kind="handoff", subject=f"#{issue} {reason.partition(';')[0]}", body=wake_text(minutes),
            request=f"fleet:wait-clock:{repo}:{issue}:{host}:{terminal}:{dispatch}:{wake.key}")
        settled = settle(mail, loop.log, listed, {decision.message_id: reason for decision in listed})
        with open_project(project.database, clock=loop.clock) as store:
            for question in reversed(wake.questions):
                if store.question_delivered(question, dispatch, wake=False) and question not in settled:
                    loop.log(f"fleet loop: mail {question}: settled: {reason}")
            if wait_clock.woken(store, lease, wake.wait) and not wake.questions:
                loop.log(f"fleet loop: {repo}#{issue}: {wake.wait}: settled: {reason}")
    except (OrcaError, StoreError, AccountsStoreError) as error:
        loop.log(f"fleet loop: {repo}#{issue}: wait clock: {error}")
