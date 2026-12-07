from functools import partial
from threading import Lock
from uuid import uuid4

from fleet.loop.decide import waiting_on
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
            leases, failed = _each_project([project], log, lambda store: (store.release_wakes(_ACTIVE),
                                                                         store.list_leases())[1])
            for lease in (lease for rows in leases for lease in rows):
                for name in (lease.session.dispatch, lease.session.terminal, f"dispatch:{lease.session.dispatch}"):
                    names[name] = (lease.session.dispatch, project)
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


def _refused(current, waiting, answered, recovery):
    return (waiting_on(current, waiting) or answered) and not (recovery and answered)


def _claim(project, lease, accounts, recovery, token):
    with open_project(project.database, accounts=accounts) as store, store.question_admission():
        current = next((row for row in store.list_leases() if (row.issue, row.role) == (lease.issue, lease.role)), None)
        if current is None or current.session != lease.session or current.updated_at != lease.updated_at:
            return None, False, set()
        answered = (lease.issue, lease.role) in store.answered_leases()
        if _refused(current, store.waiting_dispatches(), answered, recovery) or store.wake_in_progress(
                current.session.dispatch, _ACTIVE - {token}):
            return None, False, set()
        store.claim_wake(current, token)
    return current, answered, {current.session.dispatch, f"dispatch:{current.session.dispatch}",
                               current.session.terminal}


def _asking(path, aliases):
    store = DecisionsStore(path)
    senders = {decision.sender for decision in store.list_decisions() if decision.kind == "question"}
    senders |= {sender_of(message) for message in store.journaled() if message.get("type") == "question"}
    return bool(senders & aliases)


def _release(project, lease, accounts, log, token):
    _ACTIVE.discard(token)
    try:
        with open_project(project.database, accounts=accounts) as store:
            store.release_wake(token)
    except StoreError as error:
        log(f"fleet loop: {project.repository}#{lease.issue}: {error}")


def admit(orca, path, log, projects, project, lease, work, *, accounts=None, recovery=False):
    if orca is not None:
        affected = poll_mail(orca, path, log, [project], only=lease.session.dispatch)
        if affected is None or waiting_on(lease, affected):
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
    if current is None or (asking or answered) and not (recovery and answered):
        _release(project, lease, accounts, log, token)
        return None
    try:
        return work(current)
    finally:
        _release(project, lease, accounts, log, token)


def relay_late_answers(projects, orcas, log, path):
    works = {}
    for project in projects:
        try:
            with open_project(project.database) as store:
                late = store.late_answers()
                leases = {(lease.issue, lease.role): lease for lease in store.list_leases()}
        except StoreError as error:
            log(f"fleet loop: {project.repository}: late answer: {error}")
            continue
        for question, issue, role, answer in late:
            lease = leases[(issue, role)]
            if lease.session.host in orcas:
                works.setdefault(lease.session.dispatch, []).append((project, question, answer, lease))
    relay_each(str(path), {dispatch: partial(_send_late, orcas, log, items) for dispatch, items in works.items()})


def _send_late(orcas, log, items):
    for project, question, answer, _ in items:
        try:
            with open_project(project.database) as store:
                taken = store.take_late(question)
            if taken is None:
                continue
            dispatch, terminal, host, sent = taken
            if not sent:
                try:
                    orcas[host].send_text(terminal, f"{SUPERSEDES}\n\n{answer}")
                except (OrcaError, KeyError):
                    with open_project(project.database) as store:
                        store.return_late(question, dispatch)
                    raise
            with open_project(project.database) as store:
                store.question_delivered(question, dispatch)
        except (StoreError, OrcaError, KeyError) as error:
            log(f"fleet loop: {project.repository}: late answer {question}: {error}")
            return False
    return True
