"""Ties the orchestrator's open questions to the leases of the sessions that asked them."""

from threading import RLock

from fleet.loop.decide import waiting_on
from fleet.loop.mail import SUPERSEDES, check_mail
from fleet.orca import OrcaError
from fleet.orca.adapter import retry_id
from fleet.orca.custody import host_lock
from fleet.store import DecisionsStore, StoreError, open_project
from fleet.store.accounts import AccountsStoreError

MAIL_LOCK = RLock()


def question_lock(sender):
    # The CLI and loop run in separate processes.
    return host_lock(f"worker-question-{retry_id(sender.removeprefix('dispatch:'))}")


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
    with question_lock(sender):
        _, failed = _each_project(projects, log, lambda store: store.open_question(question, sender))
    return not failed


def answer_leases(projects, log, question, sender, answer):
    with question_lock(sender):
        if answer is None:
            renewed, failed = _each_project(projects, log, lambda store: store.question_delivered(question, sender))
            return any(renewed) or not failed
        taken, _ = _each_project(projects, log, lambda store: store.hold_answer(question, sender, answer))
    return any(taken)


def poll_mail(orca, path, log, projects):
    with MAIL_LOCK:
        return check_mail(orca, DecisionsStore(path), log,
                          answered=lambda question, sender, answer: answer_leases(projects, log, question, sender,
                                                                                  answer),
                          asked=lambda question, sender: register_question(projects, log, question, sender))


def mail_job(orca, path, log, projects):
    def job():
        poll_mail(orca, path, log, projects)
    return job


def admit(orca, path, log, projects, project, lease, work, *, accounts=None, recovery=False):
    with MAIL_LOCK:
        if orca is not None and not poll_mail(orca, path, log, projects):
            log(f"fleet loop: {project.repository}#{lease.issue}: mail state unknown; the {lease.role} is left alone")
            return None
        try:
            decisions = DecisionsStore(path).list_decisions()
        except AccountsStoreError as error:
            log(f"fleet loop: {error}")
            return None
        listed = {decision.sender.removeprefix("dispatch:") for decision in decisions if decision.kind == "question"}
        with question_lock(lease.session.dispatch):
            with open_project(project.database, accounts=accounts) as store:
                current = next((row for row in store.list_leases()
                                if (row.issue, row.role) == (lease.issue, lease.role)), None)
                answered = (lease.issue, lease.role) in store.answered_leases()
                waiting = store.waiting_dispatches() | listed
            if current is None or current.session != lease.session or current.updated_at != lease.updated_at:
                return None
            if (waiting_on(current, waiting) or answered) and not (recovery and answered):
                return None
            return work(current)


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
