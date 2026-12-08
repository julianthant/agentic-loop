import re

from fleet.store import Decision, StoreError, open_project

PHRASE = "stopped without reporting"
HOUR = 3600
HELD = "held"
_WAIT = re.compile(r"^\s*Waiting on:\s*(issue|ticket|custody|ci|review)\b", re.IGNORECASE)
_BOUND = {}


class StopView:
    def __init__(self, orca, projects, tracking, now):
        self.orca, self.projects, self.tracking, self.now = orca, projects, tracking, now


def bind_stops(path, orca, projects, tracking, now):
    key = str(path)
    _BOUND[key] = StopView(orca, projects, tracking, now)
    return key


def unbind_stops(key):
    _BOUND.pop(key, None)


def bound_stops(path):
    return _BOUND.get(str(path))


def stop_text(subject, body):
    return PHRASE in f"{subject or ''}\n{body or ''}".casefold()


def stop_message(message):
    return message.get("type") == "escalation" and stop_text(message.get("subject"), message.get("body"))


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


def forwarded_at(store, key):
    marker = _marker(key)
    for decision in store.list_decisions():
        if decision.message_id == marker:
            return decision.received_at
    return None


def suppress(decision, view, store, now, stop_ids):
    if view is None or decision.message_id not in stop_ids:
        return False
    if idle(view, decision.sender):
        return True
    last = forwarded_at(store, _rate_key(view, decision.sender))
    return last is not None and now - last < HOUR


def silence(store, decision):
    store.resolve(decision.message_id)
    store.add(Decision(decision.message_id, "idle stop", decision.sender, decision.subject, decision.body,
                       decision.received_at, answer=HELD))


def note_forward(store, decision, view, now, stop_ids):
    if view is None or decision.message_id not in stop_ids:
        return
    marker = _marker(_rate_key(view, decision.sender))
    store.resolve(marker)
    store.add(Decision(marker, "stop rate", decision.sender, "", "", now, forward_id=marker, answer=HELD))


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


def unleased_pending(pending, canonical, accepts):
    if not accepts(None):
        return set()
    found = set()
    for decision in pending:
        if decision.kind != "question" or decision.forward_id is not None or decision.answer is not None:
            continue
        if not stop_text(decision.subject, decision.body) or accepts(canonical(decision.sender)):
            continue
        found.add(decision.message_id)
    return found
