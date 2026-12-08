from functools import partial
from pathlib import Path
from time import time
from uuid import uuid4

from fleet.loop.mail import QUESTION_TYPES, SUPERSEDES, check_mail, intake_mail, send_leased_mail, sender_of
from fleet.loop.mail.registration import forget, registration
from fleet.loop.run import custody_wake
from fleet.loop.run.advisor import UNSENT, advisor_lock, receipted, relay_diagnosis
from fleet.loop.run.relays import RELAY_WAIT, relay_each, start_relay, start_relays
from fleet.orca import OrcaError
from fleet.store import Decision, DecisionsStore, StoreError, custody, open_project
from fleet.store.accounts import AccountsStore, AccountsStoreError
from fleet.store.diagnoses import pending_diagnoses

RECOVERY_WAIT = 30.0
SKIP_LIMIT = 3
UNKNOWN = "skipped: mail state could not be confirmed"
SLOW = "skipped: the mail relay is still running"
_ACTIVE = set()
_SLOW_RELAYS, _SKIPS = {}, {}


def cancel_replacement(database, request, accounts):
    if database and Path(database).is_file():
        with open_project(database, accounts=accounts) as store:
            store.cancel_replacement(request)


def waiting_sessions(path, log):
    try:
        decisions = DecisionsStore(path).list_decisions()
    except AccountsStoreError as error:
        log(f"fleet loop: {error}")
        return frozenset()
    return frozenset(decision.sender.removeprefix("dispatch:") for decision in decisions
                     if decision.kind == "question")


def _each_project(projects, log, work):
    results, failed = [], False
    for project in projects:
        try:
            with open_project(project.database) as store:
                results.append(work(store))
        except StoreError as error:
            failed = True
            log(f"fleet loop: {project.repository}: {error}")
    return results, failed


def register_question(projects, log, question, sender):
    opened, failed = _each_project(projects, log, lambda store: store.open_question(question, sender, _ACTIVE))
    return True in opened or None not in opened and not failed


def answer_leases(projects, log, question, sender, answer):
    if answer is None:
        renewed, failed = _each_project(projects, log, lambda store: store.question_delivered(question, sender))
        return any(renewed) or not failed
    taken, _ = _each_project(projects, log, lambda store: store.hold_answer(question, sender, answer))
    return any(taken)


def _project_mail(orca, store, log, project, only=None):
    names, failed = _each_project([project], log, lambda db: (db.release_wakes(_ACTIVE), db.seat_aliases())[1])
    if failed:
        return None
    aliases = {name: (project.repository, *owner) for name, owner in names[0].items()}

    def retired(candidates):
        with open_project(project.database) as database:
            return database.retired_questions(candidates)

    return check_mail(orca, store, log, intake=False, canonical=aliases.get,
                      accepts=lambda seat: seat is not None and only in (None, seat),
                      relay=partial(relay_each, str(store.path)),
                      answered=partial(answer_leases, [project], log),
                      asked=partial(register_question, [project], log), retired=retired)


def _general_mail(orca, store, log):
    try:
        lease_free = store.lease_free_aliases()
    except AccountsStoreError as error:
        log(f"fleet loop: {error}")
        return None

    def unowned(sender):
        if sender in lease_free:
            return lease_free[sender]
        if sender.startswith(("ctx_", "launch-", "dispatch:", "term_", "pane-")):
            return False
        return sender

    return check_mail(orca, store, log, intake=False, canonical=unowned,
                      accepts=lambda asker: asker is not False, relay=partial(relay_each, str(store.path)))


def _route_projects(orca, store, log, projects):
    def project_mail(project):
        return _project_mail(orca, store, log, project) == set()

    works = {project.repository: partial(project_mail, project) for project in projects}
    works[None] = lambda: _general_mail(orca, store, log) == set()
    return start_relays((str(store.path), "routing", uuid4()), works)


def poll_mail(orca, path, log, projects, only=None, wait=None):
    store = DecisionsStore(path)
    try:
        durable = store.has_mail()
    except AccountsStoreError as error:
        log(f"fleet loop: mail read failed: {error}")
        return None
    if only is not None:
        return _seat_mail(orca, store, log, projects[0], only, durable, RELAY_WAIT if wait is None else wait)
    pending = _route_projects(orca, store, log, projects) if durable else None
    read = intake_mail(orca, store, log)
    if read or pending is None:
        pending = _route_projects(orca, store, log, projects)
    pending(RELAY_WAIT)


def _seat_mail(orca, store, log, project, seat, durable, wait):
    key = (str(store.path), seat)
    pending = _SLOW_RELAYS.pop(key, None)
    if pending is None and durable:
        pending = start_relay((str(store.path), "targeted", uuid4(), seat),
                              lambda: _project_mail(orca, store, log, project, seat) == set())
    read = intake_mail(orca, store, log)
    if read is None:
        return None
    if read or pending is None:
        return _project_mail(orca, store, log, project, seat)
    clean = pending(wait)
    if clean is None:
        _SLOW_RELAYS[key] = pending
        return SLOW
    return set() if clean else {seat}


def _skipped(path, log, seat, reason):
    repository, issue, role = seat
    count = _SKIPS[seat] = _SKIPS.get(seat, 0) + 1
    if count == SKIP_LIMIT:
        cause = reason.removeprefix("skipped: ")
        try:
            DecisionsStore(path).add(Decision(
                _skip_flag(seat), "stuck", f"{repository}#{issue}",
                f"#{issue} {role} restart skipped {count} times in a row: {cause}",
                f"https://github.com/{repository}/issues/{issue}", time()))
        except AccountsStoreError as error:
            log(f"fleet loop: {error}")
    return reason


def _mail_confirmed(path, log, seat):
    if _SKIPS.pop(seat, 0) >= SKIP_LIMIT:
        try:
            DecisionsStore(path).resolve(_skip_flag(seat))
        except AccountsStoreError as error:
            log(f"fleet loop: {error}")


def _skip_flag(seat):
    repository, issue, role = seat
    return f"{repository}#{issue}:{role}:restart-mail-skips"


def mail_job(orca, path, log, projects):
    def check():
        accounts = AccountsStore(path)
        try:
            record = registration(accounts)
            if (terminal := record.get("terminal")) and not orca.terminal_alive(terminal):
                forget(accounts, record)
        except (OrcaError, AccountsStoreError) as error:
            log(f"fleet loop: orchestrator check failed: {error}")
        return poll_mail(orca, path, log, projects)

    return check


def _claim(project, lease, accounts, recovery, token, clock=time):
    seat = (lease.issue, lease.role)
    with open_project(project.database, accounts=accounts) as store, store.question_admission():
        current = next((row for row in store.list_leases() if (row.issue, row.role) == seat), None)
        if current is None or current.session != lease.session or current.updated_at != lease.updated_at:
            return "lease changed before admission"
        answered, unresolved = store.question_ids(current)
        if unresolved or answered and not recovery:
            return "operator question is pending"
        if current.role == "coder" and not answered and custody.parked(store, current.issue, exited=custody_wake.gone(current, clock())):
            return "the ticket is queued for a resource"
        if store.wake_in_progress(current.session.dispatch, _ACTIVE - {token}):
            return "another wake is in progress"
        store.claim_wake(current, token)
        aliases = {name for name, owner in store.seat_aliases().items() if owner == seat}
    return current, answered, aliases


def _asking(orca, path, log, aliases, carried):
    store = DecisionsStore(path)
    while True:
        request, questions, journal = store.custody()
        questions.extend((message["id"], sender_of(message)) for message in journal
                         if message.get("type") in QUESTION_TYPES)
        if any(sender in aliases and question not in carried for question, sender in questions):
            return True
        if request is None:
            return False
        if orca is None or intake_mail(orca, store, log, request) is None:
            return True


def _release(project, lease, accounts, log, token):
    _ACTIVE.discard(token)
    try:
        with open_project(project.database, accounts=accounts) as store:
            store.release_wake(token)
    except StoreError as error:
        log(f"fleet loop: {project.repository}#{lease.issue}: {error}")


def admit(orca, path, log, projects, project, lease, work, *, accounts=None, recovery=False, clock=time):
    seat = (project.repository, lease.issue, lease.role)
    if orca is not None:
        affected = poll_mail(orca, path, log, [project], only=seat, wait=RECOVERY_WAIT if recovery else RELAY_WAIT)
        if affected is None or affected == SLOW or seat in affected:
            reason = SLOW if affected == SLOW else UNKNOWN
            log(f"fleet loop: {project.repository}#{lease.issue}: {reason.removeprefix('skipped: ')}; "
                f"the {lease.role} is left alone")
            return _skipped(path, log, seat, reason) if recovery else None
        if recovery:
            _mail_confirmed(path, log, seat)
    token = uuid4().hex
    _ACTIVE.add(token)
    try:
        claim = _claim(project, lease, accounts, recovery, token, clock)
        if isinstance(claim, str):
            return f"skipped: {claim}" if recovery else None
        current, carried, aliases = claim
        if _asking(orca, path, log, aliases, carried if recovery else set()):
            return "skipped: operator mail is pending or could not be checked" if recovery else None
        return work(current)
    except AccountsStoreError as error:
        if recovery:
            raise
        log(f"fleet loop: {error}")
    finally:
        _release(project, lease, accounts, log, token)


def relay_late_answers(projects, orcas, log, path):
    relay_each(f"{path}:late", {project.repository: partial(_late, project, orcas, log, path) for project in projects})


def _late(project, orcas, log, path):
    try:
        with open_project(project.database) as store:
            late = store.late_answers()
            diagnoses = pending_diagnoses(store)
    except StoreError as error:
        log(f"fleet loop: {project.repository}: late answer: {error}")
        return False
    seats = {}
    for question, issue, role, _ in late:
        seats.setdefault((project.repository, issue, role), []).append(question)
    works = {seat: partial(_send_late, project, orcas, log, seat[1:], items) for seat, items in seats.items()}
    works |= {(project.repository, issue, "diagnosis", round_no):
              partial(_send_diagnosis, project, orcas, log, issue, round_no) for issue, round_no in diagnoses}
    return not relay_each(str(path), works)


def _send_diagnosis(project, orcas, log, issue, round_no):
    try:
        with advisor_lock(project.repository, issue, blocking=False):
            relay_diagnosis(project.database, project.repository, issue, round_no, orcas.get)
    except BlockingIOError:
        return False
    except (StoreError, OrcaError) as error:
        log(f"fleet loop: {project.repository}#{issue}: diagnosis round {round_no}: {error}")
        return False
    return True


def _late_target(project, orcas, log, seat, question):
    prefix = f"{SUPERSEDES}\n\n"
    with open_project(project.database) as store:
        taken = store.take_late(question, prefix=prefix)
        legacy = store.old_delivery(question) if taken is None else None
        current = next((row.session for row in store.list_leases() if (row.issue, row.role) == seat), None)
    if legacy is not None:
        dispatch, host = legacy
        status = orcas[host].mail_receipt(f"fleet:mail:late:{question}:{dispatch}") if host in orcas else {}
        log(f"fleet loop: {project.repository}: late answer {question}: "
            f"older status receipt {status.get('state', 'unavailable')}; wake unconfirmed")
    if taken is None or taken[2] not in orcas:
        return None
    dispatch, terminal, host, request, _, _ = taken
    if current and (dispatch, terminal, host) == (current.dispatch, current.terminal, current.host):
        return taken
    status = orcas[host].mail_receipt(request)
    with open_project(project.database) as store:
        if receipted(status):
            store.settle_late(question, dispatch)
            return None
        if status.get("state") != "absent":
            raise OrcaError(f"waiting for late answer receipt for dispatch {dispatch}")
        store.reject_late(question, dispatch)
        taken = store.take_late(question, prefix=prefix)
    return taken if taken and taken[2] in orcas else None


def _reject_late(project, question, dispatch):
    with open_project(project.database) as store:
        store.reject_late(question, dispatch)


def _deliver_late(project, orcas, question, dispatch, terminal, host, request, subject, body):
    try:
        orcas[host].send_mail(to=terminal, kind="handoff", subject=subject, body=body, request=request)
    except OrcaError as error:
        if error.code in UNSENT:
            _reject_late(project, question, dispatch)
        raise
    with open_project(project.database) as store:
        store.settle_late(question, dispatch)


def _send_late(project, orcas, log, seat, items):
    for question in items:
        try:
            send_leased_mail(partial(_late_target, project, orcas, log, seat, question),
                             partial(_deliver_late, project, orcas, question),
                             discard=partial(_reject_late, project, question))
        except (StoreError, OrcaError) as error:
            log(f"fleet loop: {project.repository}: late answer {question}: {error}")
            return False
    return True
