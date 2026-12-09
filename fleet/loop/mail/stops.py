import json
import re
from threading import Lock

from fleet.loop.mail.registration import forget, log_waiting, registration
from fleet.orca import OrcaError
from fleet.orca.failure import TERMINAL_GONE
from fleet.store import StoreError, open_project
from fleet.store.accounts import AccountsStore

NOTICE = "worker stopped without reporting"
HANDED_BACK = "the round was already handed back"
HOUR = 3600
HELD = "held"
_WAIT = re.compile(r"^\s*Waiting on:\s*(issue|ticket|custody|ci|review)\b", re.IGNORECASE)
_GUARD = Lock()
_LOCKS = {}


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


def _card_step(tracking, repository, issue):
    if tracking is None:
        return None
    try:
        rows = tracking.issues(repository)
    except Exception:
        return None
    if not isinstance(rows, list):
        return None
    for row in rows:
        if not isinstance(row, dict) or row.get("number") != issue:
            continue
        step = (row.get("card") or {}).get("step")
        return step.get("text") or "" if isinstance(step, dict) else ""
    return ""


def idle(view, sender):
    matches = _matches(view, sender)
    if not matches:
        return False
    project, lease, blocked = matches[0]
    if lease.exited:
        return False
    try:
        alive = view.orca.terminal_alive(lease.session.terminal)
    except Exception:
        return False
    if alive is not True:
        return False
    if purposeful(blocked):
        return True
    card = _card_step(view.tracking, project.repository, lease.issue)
    return card is not None and purposeful(card)


def _rate_key(view, sender):
    matches = _matches(view, sender)
    return matches[0][1].session.dispatch if matches else sender.removeprefix("dispatch:")


def _marker(key):
    return f"stop-rate:{key}"


def _guard(path):
    with _GUARD:
        return _LOCKS.setdefault(str(path), Lock())


def forwarded_at(store, key):
    marker = _marker(key)
    for decision in store.list_decisions():
        if decision.message_id == marker:
            return decision.received_at
    return None


def _recent(store, key, now):
    last = forwarded_at(store, key)
    return last is not None and now - last < HOUR


def _request(decision, terminal):
    return f"fleet:mail:forward:{decision.message_id}:{terminal}"


def _sent(status):
    receipt = status.get("receipt") or {}
    return (receipt.get("message") or {}).get("id") or receipt.get("messageId")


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


def _reconcile(orca, store, clock, view, key):
    last = forwarded_at(store, key)
    if last is not None and clock() - last < HOUR:
        return
    terminal = registration(AccountsStore(store.path)).get("terminal")
    if not terminal:
        return
    marker = _marker(key)
    for decision in store.list_decisions():
        if decision.kind != "stop" or decision.forward_id is not None or _rate_key(view, decision.sender) != key:
            continue
        status = orca.mail_receipt(_request(decision, terminal))
        sent = _sent(status) if status.get("state") == "completed" else None
        if sent:
            store.commit_stop_send(decision.message_id, sent, marker, decision.sender, clock())
            return


def _send(orca, store, log, decision, clock, key):
    accounts = AccountsStore(store.path)
    record = registration(accounts)
    registered = record.get("terminal")
    terminal = store.forward_target(decision.message_id, registered)
    if registered and terminal and terminal != registered:
        status = orca.mail_receipt(_request(decision, terminal))
        sent = _sent(status) if status.get("state") == "completed" else None
        if sent:
            store.commit_stop_send(decision.message_id, sent, _marker(key), decision.sender, clock())
            return
        if status.get("state") != "absent":
            raise OrcaError(f"waiting for the forward receipt from {terminal}")
        store.release_forward(decision.message_id, terminal)
        terminal = store.forward_target(decision.message_id, registered)
    if terminal:
        status = orca.mail_receipt(_request(decision, terminal))
        sent = _sent(status) if status.get("state") == "completed" else None
        if sent:
            store.commit_stop_send(decision.message_id, sent, _marker(key), decision.sender, clock())
            return
        try:
            forward_id = orca.send_mail(
                to=terminal, kind="question", subject=f"Question from {decision.sender}: {decision.subject}",
                body=decision.body, request=_request(decision, terminal))
        except OrcaError as error:
            if error.code not in TERMINAL_GONE:
                raise
            store.release_forward(decision.message_id, terminal)
            if record.get("terminal") == terminal:
                forget(accounts, record)
        else:
            store.commit_stop_send(decision.message_id, forward_id, _marker(key), decision.sender, clock())
            return
    log_waiting(store, decision, log)


def deliver_stop(orca, store, log, decision, clock, view, asked, closed=None):
    key = _rate_key(view, decision.sender)
    with _guard(store.path):
        _reconcile(orca, store, clock, view, key)
        current = _current(store, decision.message_id)
        if current is None or current.kind != "stop" or current.forward_id is not None or current.answer is not None:
            return True
        if idle(view, current.sender) or _recent(store, key, clock()):
            if closed is not None and not closed(current.message_id, current.sender):
                return False
            store.hold_notice(current.message_id)
            return True
        if asked and not asked(current.message_id, current.sender):
            return False
        _send(orca, store, log, current, clock, key)
        return True
