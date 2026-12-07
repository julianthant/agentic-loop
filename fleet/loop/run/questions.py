from os import getpid
from threading import Lock

from fleet.loop.decide import waiting_on
from fleet.loop.mail import SUPERSEDES, check_mail
from fleet.orca import OrcaError
from fleet.store import DecisionsStore, StoreError, open_project
from fleet.store.accounts import AccountsStoreError

MAIL_LOCK = Lock()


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
    opened, failed = _each_project(projects, log, lambda store: store.open_question(question, sender))
    return not failed and None not in opened


def answer_leases(projects, log, question, sender, answer):
    if answer is None:
        renewed, failed = _each_project(projects, log, lambda store: store.question_delivered(question, sender))
        return any(renewed) or not failed
    taken, _ = _each_project(projects, log, lambda store: store.hold_answer(question, sender, answer))
    return any(taken)


def poll_mail(orca, path, log, projects):
    return check_mail(orca, DecisionsStore(path), log, inbox_lock=MAIL_LOCK,
                      answered=lambda question, sender, answer: answer_leases(projects, log, question, sender, answer),
                      asked=lambda question, sender: register_question(projects, log, question, sender))


def mail_job(orca, path, log, projects):
    def job():
        poll_mail(orca, path, log, projects)
    return job


def admit(orca, path, log, projects, project, lease, work, *, accounts=None, recovery=False):
    affected = poll_mail(orca, path, log, projects) if orca is not None else frozenset()
    if affected is None or waiting_on(lease, affected):
        log(f"fleet loop: {project.repository}#{lease.issue}: mail state unknown; the {lease.role} is left alone")
        return None
    try:
        decisions = DecisionsStore(path).list_decisions()
    except AccountsStoreError as error:
        log(f"fleet loop: {error}")
        return None
    listed = {decision.sender.removeprefix("dispatch:") for decision in decisions if decision.kind == "question"}
    with open_project(project.database, accounts=accounts) as store, store.question_admission():
        current = next((row for row in store.list_leases() if (row.issue, row.role) == (lease.issue, lease.role)), None)
        if current is None or current.session != lease.session or current.updated_at != lease.updated_at:
            return None
        answered = (lease.issue, lease.role) in store.answered_leases()
        if (waiting_on(current, store.waiting_dispatches() | listed) or answered) and not (recovery and answered):
            return None
        if store.wake_in_progress(current.session.dispatch):
            return None
        store.claim_wake(current, getpid())
    try:
        return work(current)
    finally:
        try:
            with open_project(project.database, accounts=accounts) as store:
                store.release_wake(current.session.dispatch, getpid())
        except StoreError as error:
            log(f"fleet loop: {project.repository}#{lease.issue}: {error}")


def relay_late_answers(projects, orcas, log):
    for project in projects:
        try:
            with open_project(project.database) as store:
                late = store.late_answers()
                leases = {(lease.issue, lease.role): lease for lease in store.list_leases()}
            for question, issue, role, answer in late:
                lease = leases[(issue, role)]
                orca = orcas.get(lease.session.host)
                if orca is None:
                    continue
                orca.send_text(lease.session.terminal, f"{SUPERSEDES}\n\n{answer}")
                with open_project(project.database) as store:
                    store.question_delivered(question, lease.session.dispatch)
        except (StoreError, OrcaError) as error:
            log(f"fleet loop: {project.repository}: late answer: {error}")
