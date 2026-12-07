from functools import partial
from threading import Lock
from uuid import uuid4

from fleet.loop.mail import SUPERSEDES, check_mail, sender_of
from fleet.loop.run.relays import relay_each
from fleet.orca import OrcaError
from fleet.store import DecisionsStore, StoreError, open_project
from fleet.store.accounts import AccountsStoreError

MAIL_LOCK = Lock()
_ACTIVE = set()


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


def _identities(projects, log, path):
    names = {}

    def lookup(project):
        def work():
            found, failed = _each_project([project], log, lambda store: (store.release_wakes(_ACTIVE),
                                                                        store.seat_aliases())[1])
            for aliases in found:
                for name, (issue, role) in aliases.items():
                    names[name] = ((project.repository, issue, role), project)
            return not failed
        return work

    relay_each(f"{path}:identities", {project.repository: lookup(project) for project in projects})
    return names


def poll_mail(orca, path, log, projects, only=None):
    names = _identities(projects, log, path)

    def owning(sender):
        return [names[sender][1]] if sender in names else projects

    return check_mail(orca, DecisionsStore(path), log, inbox_lock=MAIL_LOCK, only=only,
                      canonical=lambda sender: names[sender][0] if sender in names else sender.removeprefix("dispatch:"),
                      relay=partial(relay_each, str(path)),
                      answered=lambda question, sender, answer: answer_leases(owning(sender), log, question, sender,
                                                                              answer),
                      asked=lambda question, sender: register_question(owning(sender), log, question, sender))


def mail_job(orca, path, log, projects):
    def job():
        poll_mail(orca, path, log, projects)
    return job


def _claim(project, lease, accounts, recovery, token):
    seat = (lease.issue, lease.role)
    with open_project(project.database, accounts=accounts) as store, store.question_admission():
        current = next((row for row in store.list_leases() if (row.issue, row.role) == seat), None)
        if current is None or current.session != lease.session or current.updated_at != lease.updated_at:
            return None, False, set()
        answered = seat in store.answered_leases()
        if (_refused(seat in store.waiting_seats(), answered, recovery)
                or store.wake_in_progress(current.session.dispatch, _ACTIVE - {token})):
            return None, False, set()
        store.claim_wake(current, token)
        aliases = {name for name, owner in store.seat_aliases().items() if owner == seat}
    return current, answered, aliases


def _refused(asking, answered, recovery):
    return (asking or answered) and not (recovery and answered)


def _asking(path, aliases):
    with MAIL_LOCK:
        senders, journal = DecisionsStore(path).custody()
    senders |= {sender_of(message) for message in journal if message.get("type") == "question"}
    return bool(senders & aliases)


def _release(project, lease, accounts, log, token):
    _ACTIVE.discard(token)
    try:
        with open_project(project.database, accounts=accounts) as store:
            store.release_wake(token)
    except StoreError as error:
        log(f"fleet loop: {project.repository}#{lease.issue}: {error}")


def admit(orca, path, log, projects, project, lease, work, *, accounts=None, recovery=False):
    seat = (project.repository, lease.issue, lease.role)
    if orca is not None:
        affected = poll_mail(orca, path, log, [project], only=seat)
        if affected is None or seat in affected:
            log(f"fleet loop: {project.repository}#{lease.issue}: mail state unknown; the {lease.role} is left alone")
            return None
    token = uuid4().hex
    _ACTIVE.add(token)
    try:
        current, answered, aliases = _claim(project, lease, accounts, recovery, token)
        asking = current is not None and _asking(path, aliases)
    except AccountsStoreError as error:
        log(f"fleet loop: {error}")
        current = None
    except BaseException:
        _release(project, lease, accounts, log, token)
        raise
    if current is None or _refused(asking, answered, recovery):
        _release(project, lease, accounts, log, token)
        return None
    try:
        return work(current)
    finally:
        _release(project, lease, accounts, log, token)


def relay_late_answers(projects, orcas, log, path):
    relay_each(f"{path}:late", {project.repository: partial(_late, project, orcas, log, path) for project in projects})


def _late(project, orcas, log, path):
    try:
        with open_project(project.database) as store:
            late = store.late_answers()
    except StoreError as error:
        log(f"fleet loop: {project.repository}: late answer: {error}")
        return False
    seats = {}
    for question, issue, role, answer in late:
        seats.setdefault((project.repository, issue, role), []).append((question, answer))
    failed = relay_each(str(path), {seat: partial(_send_late, project, orcas, log, items)
                                    for seat, items in seats.items()})
    return not failed


def _send_late(project, orcas, log, items):
    for question, answer in items:
        try:
            with open_project(project.database) as store:
                taken = store.take_late(question)
            if taken is None:
                continue
            dispatch, terminal, host = taken
            if host not in orcas:
                continue
            orcas[host].send_mail(to=terminal, kind="status", subject="Answer to your question",
                                  body=f"{SUPERSEDES}\n\n{answer}", request=f"fleet:mail:late:{question}:{dispatch}")
            with open_project(project.database) as store:
                store.settle_late(question, dispatch)
        except (StoreError, OrcaError) as error:
            log(f"fleet loop: {project.repository}: late answer {question}: {error}")
            return False
    return True
