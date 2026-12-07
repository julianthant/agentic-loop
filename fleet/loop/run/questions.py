"""Ties the orchestrator's open questions to the leases of the sessions that asked them."""

from functools import partial

from fleet.loop.mail import check_mail
from fleet.store import DecisionsStore, open_project
from fleet.store.accounts import AccountsStoreError


def waiting_sessions(path, log):
    try:
        decisions = DecisionsStore(path).list_decisions()
    except AccountsStoreError as error:
        log(f"fleet loop: {error}")
        return frozenset()
    return frozenset(decision.sender.removeprefix("dispatch:") for decision in decisions
                     if decision.kind == "question")


def answer_leases(projects, sender, answer):
    for project in projects:
        with open_project(project.database) as store:
            store.question_answered(sender, answer)


def mail_job(orca, path, log, projects):
    return partial(check_mail, orca, DecisionsStore(path), log, answered=partial(answer_leases, projects))
