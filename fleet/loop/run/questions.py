"""Ties the orchestrator's open questions to the leases of the sessions that asked them."""

from threading import Lock

from fleet.loop.decide import waiting_on
from fleet.loop.mail import check_mail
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


def answer_leases(projects, log, sender, answer):
    taken = failed = False
    for project in projects:
        try:
            with open_project(project.database) as store:
                taken = bool(store.question_answered(sender, answer)) or taken
        except StoreError as error:
            failed = True
            log(f"fleet loop: {project.repository}: {error}")
    return answer is None or taken or not failed


def mail_job(orca, path, log, projects):
    def job():
        with MAIL_LOCK:
            check_mail(orca, DecisionsStore(path), log, answered=lambda sender, answer: answer_leases(
                projects, log, sender, answer))
    return job


def awaiting_answer(orca, path, log, projects, project, lease):
    if orca is not None:
        try:
            mail_job(orca, path, log, projects)()
        except (OrcaError, AccountsStoreError) as error:
            log(f"fleet loop: mail before replacing {project.repository}#{lease.issue}: {error}")
    if not waiting_on(lease, waiting_sessions(path, log)):
        return False
    with open_project(project.database) as store:
        return (lease.issue, lease.role) not in store.answers()
