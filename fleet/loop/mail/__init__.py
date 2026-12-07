import json
from contextlib import nullcontext
from time import time
from uuid import uuid4

from fleet.orca import OrcaError
from fleet.store import Decision
from fleet.store.accounts import AccountsStoreError

ORCHESTRATOR_TAB = "orchestrator"
WORKER_MAIL_KINDS = ("question", "failed report")
SUPERSEDES = ("The orchestrator's answer to your question follows. It replaces any decision you made yourself "
              "after Orca said your coordinator stopped: act on it and undo what it contradicts. Run fleet track "
              "now to set your card's stage and step back to the work you resume.")

__all__ = ["ORCHESTRATOR_TAB", "check_mail", "sort_mail"]


def _payload(message):
    payload = message.get("payload")
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except ValueError:
            return {}
    return payload if isinstance(payload, dict) else {}


def sort_mail(message, forward_ids):
    thread = message.get("thread_id")
    if thread in forward_ids and thread != message.get("id"):
        return "answer"
    if message.get("type") == "question":
        return "forward"
    if message.get("type") == "worker_done" and _payload(message).get("outcome") == "failed":
        return "forward"
    return "drop"


_HELD = {}


def _plain(sender):
    return sender.removeprefix("dispatch:")


def _inline(works):
    return {asker for asker, work in works.items() if not work()}


def _receive(orca, store, log, now, canonical):
    held = _HELD.setdefault(str(store.path), {})
    try:
        request = store.read_request(f"fleet:mail:read:{uuid4()}")
        batch = orca.read_mail(request=request)
        forwarded = {decision.forward_id: decision for decision in store.list_decisions() if decision.forward_id}
    except (OrcaError, AccountsStoreError) as error:
        log(f"fleet loop: mail read failed: {error}")
        return None
    unstored = set()
    for message in [*held.values(), *(message for message in batch if message.get("id") not in held)]:
        sender = _sender(message)
        try:
            pile = sort_mail(message, forwarded)
            if pile == "forward":
                kind = "question" if message.get("type") == "question" else "failed report"
                store.add(Decision(message["id"], kind, sender, message.get("subject") or "",
                                   message.get("body") or "", now()))
            elif pile == "answer":
                thread = message["thread_id"]
                decision = forwarded[thread]
                sender = decision.sender if decision.kind in WORKER_MAIL_KINDS else None
                if sender is not None:
                    store.record_answer(thread, message.get("body") or "")
                else:
                    log(f"fleet loop: mail {message.get('id')}: ignored reply to a loop notification")
            else:
                log(f"fleet loop: mail {message.get('id')} ({message.get('type')} from {sender}): dropped")
            held.pop(message.get("id"), None)
        except Exception as error:
            if isinstance(error, AccountsStoreError) and message.get("id"):
                held[message["id"]] = message
            if sender:
                unstored.add(canonical(sender))
            log(f"fleet loop: mail {message.get('id')}: {type(error).__name__}: {error}")
    store.close_read(request)
    return unstored


def check_mail(orca, store, log=print, *, now=time, tab=ORCHESTRATOR_TAB, answered=None, asked=None,
               inbox_lock=None, canonical=_plain, only=None, relay=_inline):
    try:
        with inbox_lock if inbox_lock is not None else nullcontext():
            unstored = _receive(orca, store, log, now, canonical)
        if unstored is None:
            return None
        pending = store.list_decisions()
    except AccountsStoreError as error:
        log(f"fleet loop: mail read failed: {error}")
        return None
    groups = {}
    for decision in pending:
        worker = decision.kind in WORKER_MAIL_KINDS
        asker = canonical(decision.sender) if worker else None
        if asker in unstored or decision.answer is not None and not worker or only is not None and asker != only:
            continue
        groups.setdefault(asker, []).append(decision)
    context = (orca, store, log, tab, answered, asked)
    works = {asker: (lambda group=group: _deliver(context, group)) for asker, group in groups.items()}
    return unstored | (relay(works) - {None})


def _deliver(context, group):
    orca, store, log, tab, answered, asked = context
    try:
        current = {decision.message_id: decision for decision in store.list_decisions()}
    except AccountsStoreError as error:
        log(f"fleet loop: mail read failed: {error}")
        return False
    clean = True
    for decision in (current[decision.message_id] for decision in group if decision.message_id in current):
        try:
            if (asked and decision.kind == "question" and decision.forward_id is None and decision.answer is None
                    and not asked(decision.message_id, decision.sender)):
                clean = False
                continue
            if decision.answer is not None:
                undelivered = None
                try:
                    orca.reply(decision.message_id, f"{SUPERSEDES}\n\n{decision.answer}",
                               request=f"fleet:mail:relay:{decision.message_id}")
                except OrcaError as error:
                    if error.code != "dispatch_inactive":
                        raise
                    log(f"fleet loop: mail {decision.message_id}: its sender has finished; answer not relayed")
                    undelivered = decision.answer
                if (answered and decision.kind == "question"
                        and not answered(decision.message_id, decision.sender, undelivered)):
                    log(f"fleet loop: mail {decision.message_id}: no lease took the answer; it waits for the next check")
                    clean = False
                    continue
                store.resolve(decision.message_id)
            elif decision.forward_id is None:
                orchestrator = orca.find_tab(tab)
                if orchestrator is None:
                    log(f"fleet loop: no tab titled {tab}; {decision.message_id} waits for the next check")
                    continue
                forward_id = orca.send_mail(
                    to=orchestrator, kind="question",
                    subject=f"{decision.kind.capitalize()} from {decision.sender}: {decision.subject}",
                    body=decision.body, request=f"fleet:mail:forward:{decision.message_id}:{orchestrator}")
                store.mark_forwarded(decision.message_id, forward_id)
        except Exception as error:
            clean = False
            log(f"fleet loop: mail {decision.message_id}: {type(error).__name__}: {error}")
    return clean


def _sender(message):
    return _payload(message).get("dispatchId") or message.get("from_handle") or message.get("from") or "unknown"
