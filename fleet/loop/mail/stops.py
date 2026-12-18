import json
import re

from fleet.store import StoreError, open_project

NOTICE = "worker stopped without reporting"
HANDED_BACK = "the round was already handed back"
HELD = "held"
_WAIT = re.compile(r"^\s*Waiting on:\s*(issue|ticket|custody|ci|review)\b", re.IGNORECASE)


class StopView:
    def __init__(self, orca, projects, tracking, now):
        self.orca, self.projects, self.tracking, self.now = orca, projects, tracking, now


def _payload(message):
    payload = message.get("payload")
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except ValueError:
            return {}
    return payload if isinstance(payload, dict) else {}


def stop_message(message):
    subject = (message.get("subject") or "").strip().casefold()
    if message.get("type") != "escalation" or subject != NOTICE:
        return False
    return _payload(message).get("stopReason") in (None, "finished")


def purposeful(text):
    return bool(text) and bool(_WAIT.match(str(text).replace("`", " ")))


def _names(sender):
    return {sender, sender.removeprefix("dispatch:")}


def _matches(view, sender):
    names = _names(sender)
    found = []
    for project in view.projects:
        try:
            with open_project(project.database) as store:
                for lease in store.list_leases():
                    session = lease.session
                    if names & {session.dispatch, f"dispatch:{session.dispatch}", session.terminal}:
                        row = store.ticket_round(project.repository, lease.issue)
                        found.append((project, lease, None if row is None else row.blocked))
        except StoreError:
            continue
    return found


def leased(view, sender):
    return bool(_matches(view, sender))


def handed_back(view, sender):
    names = _names(sender)
    for project in view.projects:
        try:
            with open_project(project.database) as store:
                leased_issues = {lease.issue for lease in store.list_leases() if lease.role == "coder"}
                for state in store.ticket_rounds(project.repository).values():
                    if _returned(state, store.parked_coder(state.issue), names, leased_issues):
                        return True
        except StoreError:
            continue
    return False


def _returned(state, parked, names, leased_issues):
    session = parked.session if parked is not None and not parked.closed else None
    recorded = {state.dispatch, f"dispatch:{state.dispatch}", state.terminal}
    parked_as = set() if session is None else {session.dispatch, f"dispatch:{session.dispatch}", session.terminal}
    return (state.state != "coding" and state.issue not in leased_issues and session is not None
            and session.dispatch == state.dispatch and bool(names & recorded) and bool(names & parked_as))


def _current(store, message_id):
    return next((row for row in store.list_decisions() if row.message_id == message_id), None)


def adopt_unleased(inbox, accepts, view, identify):
    adopted = set()
    if view is None or not accepts(None):
        return adopted
    for asker, items in list(inbox.items()):
        if accepts(asker):
            continue
        kept = []
        for item in items:
            message = item[1]
            if stop_message(message) and not leased(view, identify(message)):
                adopted.add(message["id"])
                inbox.setdefault(None, []).append(item)
            else:
                kept.append(item)
        if kept:
            inbox[asker] = kept
        else:
            del inbox[asker]
    return adopted


def unleased_pending(pending, canonical, accepts, view):
    if view is None or not accepts(None):
        return set()
    found = set()
    for decision in pending:
        if decision.kind != "stop" or decision.forward_id is not None or decision.answer is not None:
            continue
        if leased(view, decision.sender) or accepts(canonical(decision.sender)):
            continue
        found.add(decision.message_id)
    return found


def deliver_stop(store, decision, closed=None):
    current = _current(store, decision.message_id)
    if current is None or current.kind != "stop" or current.answer is not None:
        return True
    if closed is not None and not closed(current.message_id, current.sender):
        return False
    store.hold_notice(current.message_id)
    return True
