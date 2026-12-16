from functools import partial
from pathlib import Path
from time import time
from uuid import uuid4

from fleet.loop.mail import (QUESTION_TYPES, SUPERSEDES, check_mail, intake_mail, send_leased_mail,
                            sender_of)
from fleet.loop.mail.registration import verify_registration
from fleet.loop.mail.settle import auto_settle
from fleet.loop.mail.stops import StopView
from fleet.loop.run import custody_wake
from fleet.loop.run.advisor import UNSENT, advisor_lock, receipted, relay_diagnosis
from fleet.loop.run.relays import RELAY_WAIT, relay_each, start_relay, start_relays
from fleet.orca import OrcaError
from fleet.store import Decision, DecisionsStore, StoreError, custody, open_project
from fleet.store.accounts import AccountsStoreError
from fleet.store.diagnoses import pending_diagnoses

RECOVERY_WAIT = 30.0
UNKNOWN = "skipped: mail state could not be confirmed"
INBOX_UNKNOWN = "skipped: inbox read could not be confirmed"
SLOW = "skipped: the mail relay is still running"
_ACTIVE = set()
_SLOW_RELAYS, _SKIPS = {}, {}


def reserve_replacement(occupant, request, accounts, frozen_dispatch):
    if occupant and Path(occupant[0]).is_file():
        with open_project(occupant[0], accounts=accounts) as store:
            return store.reserve_replacement(*occupant[1:], request, frozen_dispatch=frozen_dispatch)
    if frozen_dispatch is not None:
        raise StoreError("the frozen brief lost its project store")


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


def close_stop_question(projects, log, question, sender):
    def work(store):
        if any(question in store.question_ids(lease)[1] for lease in store.list_leases()):
            store.question_delivered(question, sender, wake=False)
        else:
            store.drop_question(question)
        return True

    _results, failed = _each_project(projects, log, work)
    return not failed


def _project_mail(orca, store, log, project, only=None, confirmed=False, settle=False, view=None):
    names, failed = _each_project([project], log, lambda db: (
        db.release_wakes(_ACTIVE), db.note_forwards(store), db.seat_aliases())[2])
    if failed:
        return None
    aliases = {name: (project.repository, *owner) for name, owner in names[0].items()}

    def retired(candidates):
        with open_project(project.database) as database:
            return database.retired_questions(candidates)

    return check_mail(orca, store, log, intake=False, canonical=aliases.get,
                      accepts=lambda seat: seat is not None and only in (None, seat),
                      relay=(lambda works: set()) if settle else partial(relay_each, str(store.path)),
                      answered=partial(answer_leases, [project], log),
                      asked=partial(register_question, [project], log),
                      closed=partial(close_stop_question, [project], log),
                      retired=retired, confirmed=confirmed, view=view)


def _general_mail(orca, store, log, projects, view=None):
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
                      accepts=lambda asker: asker is not False, relay=partial(relay_each, str(store.path)),
                      closed=partial(close_stop_question, projects, log), view=view)


def _route_projects(orca, store, log, projects, confirmed=False, view=None):
    def project_mail(project):
        return _project_mail(orca, store, log, project, confirmed=confirmed, view=view) == set()

    works = {project.repository: partial(project_mail, project) for project in projects}
    works[None] = lambda: _general_mail(orca, store, log, projects, view) == set()
    return start_relays((str(store.path), "routing", uuid4()), works)


def poll_mail(orca, path, log, projects, only=None, *, recovery=False, tracking=None, now=time):
    view = StopView(orca, projects, tracking, now)
    store = DecisionsStore(path)
    try:
        durable = store.has_mail()
    except AccountsStoreError as error:
        log(f"fleet loop: mail read failed: {error}")
        return None
    if only is not None:
        return _seat_mail(orca, store, log, projects[0], only, durable, recovery, view)
    read = intake_mail(orca, store, log)
    confirmed = bool(read) or read == 0 and not durable
    pending = _route_projects(orca, store, log, projects, confirmed, view)
    pending(RELAY_WAIT)
    if read == 0:
        for project in projects:
            _project_mail(orca, store, log, project, confirmed=True, settle=True, view=view)


def _seat_mail(orca, store, log, project, seat, durable, recovery, view):
    key = (str(store.path), seat)
    pending = _SLOW_RELAYS.pop(key, None)
    if pending is None and durable:
        pending = start_relay((str(store.path), "targeted", uuid4(), seat),
                              lambda: _project_mail(orca, store, log, project, seat, view=view) == set())
    read = intake_mail(orca, store, log, recovery=recovery)
    if read is None:
        return INBOX_UNKNOWN
    if read or pending is None:
        return _project_mail(orca, store, log, project, seat, True, view=view)
    clean = pending(RECOVERY_WAIT if recovery else RELAY_WAIT)
    if clean is None:
        _SLOW_RELAYS[key] = pending
        return SLOW
    _project_mail(orca, store, log, project, seat, True, True, view)
    return set() if clean else {seat}


def _skipped(path, log, seat, lease, reason, now):
    repository, issue, role = seat
    dispatch = lease.session.dispatch
    key = (str(path), seat)
    previous = _SKIPS.get(key)
    count = previous[2] + 1 if previous and previous[0] == dispatch else 1
    at = previous[3] if count > 1 else now
    _SKIPS[key] = (dispatch, reason, count, at)
    limit = _skip_limit(reason)
    if count >= limit:
        cause = reason.removeprefix("skipped: ")
        sender = _skip_sender(seat)
        try:
            DecisionsStore(path).sync_backstop(sender, [Decision(
                f"{sender}:{role}:restart-mail-skips:{cause}", "stuck", sender,
                f"#{issue} {role} restart skipped {limit} times in a row: {cause}",
                f"https://github.com/{repository}/issues/{issue}", at)])
        except AccountsStoreError as error:
            log(f"fleet loop: {error}")
    return reason


def _mail_confirmed(path, log, seat):
    _SKIPS.pop((str(path), seat), None)
    try:
        DecisionsStore(path).sync_backstop(_skip_sender(seat), [])
    except AccountsStoreError as error:
        log(f"fleet loop: {error}")


def _skip_limit(reason):
    return 3 if reason == SLOW else 2


def restart_mail_flags(path, leases):
    for lease in leases:
        seat = (lease.repository, lease.issue, lease.role)
        if skipped := _SKIPS.get((str(path), seat)):
            dispatch, reason, count, at = skipped
            if dispatch == lease.session.dispatch and count >= _skip_limit(reason):
                yield {"repository": lease.repository, "issue": lease.issue, "tier": lease.session.tier,
                       "condition": "restart-mail", "reason": reason.replace("skipped: ", "Restart blocked: ", 1),
                       "at": at}


def _skip_sender(seat):
    repository, issue, _ = seat
    return f"{repository}#{issue}"


def mail_job(orca, path, log, projects, tracking=None, now=time):
    def check():
        auto_settle(DecisionsStore(path), log, projects, tracking)
        polled = poll_mail(orca, path, log, projects, tracking=tracking, now=now)
        verify_registration(orca, path, log)
        auto_settle(DecisionsStore(path), log, projects, tracking, late=True)
        return polled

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


def _asking(orca, path, log, aliases, carried, recovery):
    store = DecisionsStore(path)
    while True:
        request, questions, journal = store.custody()
        questions.extend((message["id"], sender_of(message)) for message in journal
                         if message.get("type") in QUESTION_TYPES)
        if any(sender in aliases and question not in carried for question, sender in questions):
            return "skipped: operator mail is pending or could not be checked"
        if request is None:
            return None
        if orca is None or intake_mail(orca, store, log, request, recovery=recovery) is None:
            return INBOX_UNKNOWN


def _release(project, lease, accounts, log, token):
    _ACTIVE.discard(token)
    try:
        with open_project(project.database, accounts=accounts) as store:
            store.release_wake(token)
    except StoreError as error:
        log(f"fleet loop: {project.repository}#{lease.issue}: {error}")


def admit(orca, path, log, projects, project, lease, work, *, accounts=None, recovery=False, carry_answers=True,
          clock=time, tracking=None):
    seat = (project.repository, lease.issue, lease.role)
    if orca is not None:
        affected = poll_mail(orca, path, log, [project], only=seat, recovery=recovery, tracking=tracking,
                             now=clock)
        if affected is None or isinstance(affected, str) or seat in affected:
            reason = affected if isinstance(affected, str) else UNKNOWN
            log(f"fleet loop: {project.repository}#{lease.issue}: {reason.removeprefix('skipped: ')}; "
                f"the {lease.role} is left alone")
            return _skipped(path, log, seat, lease, reason, clock()) if recovery else None
    token = uuid4().hex
    _ACTIVE.add(token)
    confirmed = False
    try:
        claim = _claim(project, lease, accounts, recovery and carry_answers, token, clock)
        if isinstance(claim, str):
            confirmed = True
            return f"skipped: {claim}" if recovery else None
        current, carried, aliases = claim
        hold = _asking(orca, path, log, aliases, carried if recovery else set(), recovery)
        if recovery and hold == INBOX_UNKNOWN:
            return _skipped(path, log, seat, lease, hold, clock())
        confirmed = True
        if hold:
            return hold if recovery else None
        return work(current)
    except AccountsStoreError as error:
        if recovery:
            raise
        log(f"fleet loop: {error}")
    finally:
        if recovery and confirmed:
            _mail_confirmed(path, log, seat)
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
