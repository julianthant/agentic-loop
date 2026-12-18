from fleet.loop.issue import decision_issue, issue_state
from fleet.loop.mail.tickets import ticket_of
from fleet.loop.mail.stops import HELD, purposeful
from fleet.store import StoreError, open_project
from fleet.store.accounts import AccountsStoreError

SETTLED_KINDS = ("question", "stop", "idle stop", "stop rate", "failed report")
UNDELIVERABLE = "answered-undeliverable: the asker is gone"
GONE = "the asker's dispatch has exited with no live lease"


def settle_reason(decision, issue, live, closed, waiting, late=False):
    asked = decision.kind == "question"
    if late != asked:
        return None
    if issue in closed:
        return f"ticket #{issue} is closed"
    if not live:
        return UNDELIVERABLE if decision.answer not in (None, HELD) else GONE
    if live and decision.kind == "idle stop" and waiting:
        return f"the worker waits on purpose ({waiting})"
    return None


def _issue_state(tracking, repository, issue, cache):
    key = (repository, issue)
    if key not in cache:
        try:
            state = issue_state(tracking, *key) if tracking is not None else None
            cache[key] = decision_issue(tracking, *key).get("state") if state == "closed" else state
        except Exception:
            cache[key] = None
    return cache[key]


def _facts(projects, decision, tracking, cache, awaiting=frozenset()):
    for project in projects:
        try:
            with open_project(project.database) as store:
                seat = store.asker_seat(decision.sender)
                if seat is None:
                    continue
                issue, live = seat
                if (live and decision.answer == HELD and decision.sender not in awaiting
                        and store.retired_questions({decision.message_id: decision.sender})):
                    live = False
                round_row = store.ticket_round(project.repository, issue)
        except StoreError:
            continue
        closed = {issue} if _issue_state(tracking, project.repository, issue, cache) == "closed" else set()
        blocked = None if round_row is None else round_row.blocked
        return issue, live, closed, blocked if purposeful(blocked) else None
    return None


def settlements(decisions, projects, tracking, late=False):
    found, cache = {}, {}
    awaiting = {row.sender for row in decisions if row.forward_id is not None and row.answer is None}
    for decision in decisions:
        if decision.kind not in SETTLED_KINDS:
            if not late and (ticket := ticket_of(decision)) and _issue_state(tracking, *ticket, cache) == "closed":
                found[decision.message_id] = f"ticket #{ticket[1]} is closed"
            continue
        facts = _facts(projects, decision, tracking, cache, awaiting)
        if facts is not None and (reason := settle_reason(decision, *facts, late)):
            found[decision.message_id] = reason
    return found


def settle(store, log, decisions, reasons, now=None):
    by_id = {decision.message_id: decision for decision in decisions}
    settled = store.settle_stranded({question: by_id[question].forward_id for question in reasons if question in by_id}, now)
    for question in settled:
        log(f"fleet loop: mail {question}: settled: {reasons[question]}")
    return set(settled)


def auto_settle(store, log, projects, tracking, late=False):
    try:
        decisions = store.list_decisions()
        reasons = settlements(decisions, projects, tracking, late)
        return settle(store, log, decisions, reasons) if reasons else set()
    except AccountsStoreError as error:
        log(f"fleet loop: settle failed: {error}")
        return set()


def settle_by_hand(store, message_id, reason, log, now=None):
    if not store.settle_stranded({message_id: None}, now, manual=True):
        return False
    log(f"fleet loop: mail {message_id}: settled: settled by hand: {reason}")
    return True
