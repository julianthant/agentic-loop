import json
from functools import partial
from time import time
from uuid import uuid4

from fleet.loop.mail.registration import forget, log_waiting, registration
from fleet.loop.mail.stops import (adopt_unleased, bound_stops, note_forward, silence, stop_message, stop_text,
                                  suppress, unleased_pending)
from fleet.orca import OrcaError
from fleet.orca.failure import TERMINAL_GONE
from fleet.store import Decision, StoreError
from fleet.store.accounts import AccountsStore, AccountsStoreError

QUESTION_TYPES = ("question", "escalation")
WORKER_MAIL_KINDS = ("question", "failed report")
SUPERSEDES = ("The orchestrator's answer to your question follows. It replaces any decision you made yourself "
              "after Orca said your coordinator stopped: act on it and undo what it contradicts. Run fleet track "
              "now to set your card's stage and step back to the work you resume.")

__all__ = ["QUESTION_TYPES", "check_mail", "sender_of", "sort_mail"]


def send_leased_mail(resolve, deliver, *, discard=None):
    target = resolve()
    if target is None:
        return None
    for attempt in range(2):
        try:
            return deliver(*target)
        except OrcaError as error:
            if error.code != "consumer_fenced":
                raise
            replacement = None if attempt else resolve()
            if replacement is not None and replacement[:2] != target[:2]:
                target = replacement
                continue
            if replacement is not None and discard is not None:
                discard(replacement[0])
            raise OrcaError(f"mail to dispatch {target[0]} was fenced: {error}", error.code) from error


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
    if message.get("type") in QUESTION_TYPES:
        return "forward"
    if message.get("type") == "worker_done" and _payload(message).get("outcome") == "failed":
        return "forward"
    return "drop"


def _plain(sender):
    return sender.removeprefix("dispatch:")


def _inline(works):
    return {asker for asker, work in works.items() if not work()}


def completed_batch(orca, request):
    status = orca.mail_receipt(request)
    if (status.get("state"), status.get("method")) != ("completed", "orchestration.check"):
        return None
    receipt = status.get("receipt") or {}
    batch = receipt.get("messages")
    if (not isinstance(batch, list) or receipt.get("count") != len(batch)
            or not all(isinstance(message, dict) for message in batch)
            or receipt.get("cancelled") or receipt.get("connectionLost") or receipt.get("timedOut")
            or batch and receipt.get("deliveryAcknowledged") is not True):
        return None
    return batch


def keep_identified(log, batch):
    messages = []
    for message in batch:
        if not message.get("id"):
            log(f"fleet loop: mail without an id ({message.get('type')} from {sender_of(message)}): dropped")
        else:
            messages.append(message)
    return messages


def intake_mail(orca, store, log, request=None, *, recovery=False):
    replayed = False
    try:
        if request is None:
            request = store.read_request(f"fleet:mail:read:{uuid4()}")
        try:
            batch = orca.read_mail(request=request)
        except OrcaError as error:
            if not recovery and error.code != "request_mismatch":
                raise
            batch, replayed = completed_batch(orca, request), True
            if batch is None:
                raise
        messages = keep_identified(log, batch)
        store.journal(request, messages)
    except (OrcaError, AccountsStoreError) as error:
        log(f"fleet loop: mail read failed: {error}")
        return None
    if not replayed:
        return len(messages)
    fresh = intake_mail(orca, store, log)
    return None if fresh is None else fresh + len(messages)


def _route(message, forwarded, awaiting):
    pile = sort_mail(message, forwarded)
    if pile == "answer":
        decision = forwarded[message["thread_id"]]
        return pile, decision.sender if decision.kind in WORKER_MAIL_KINDS else None
    if pile == "drop" and awaiting and message.get("thread_id") not in (None, message.get("id")):
        return "wait", None
    return pile, sender_of(message) if pile == "forward" else None


def _receipt(pile, message, now):
    if pile == "forward":
        kind = "question" if message.get("type") in QUESTION_TYPES else "failed report"
        return {"decision": Decision(message["id"], kind, sender_of(message), message.get("subject") or "",
                                     message.get("body") or "", now())}
    if pile == "answer":
        return {"thread": message["thread_id"], "answer": message.get("body") or ""}
    return {}


def _receipts(store, log, now, messages):
    clean = True
    for pile, message in messages:
        try:
            if not store.receive(message["id"], **_receipt(pile, message, now)):
                continue
            if pile == "notice":
                log(f"fleet loop: mail {message['id']}: ignored reply to a loop notification")
            elif pile == "drop":
                log(f"fleet loop: mail {message['id']} ({message.get('type')} from {sender_of(message)}): dropped")
        except Exception as error:
            clean = False
            log(f"fleet loop: mail {message['id']}: {type(error).__name__}: {error}")
    return clean


def _relayable(decision):
    return decision.kind in WORKER_MAIL_KINDS or decision.answer is None


def _asker(canonical, decision):
    return canonical(decision.sender) if decision.kind in WORKER_MAIL_KINDS else None


def _supersede(store, log, journal, pending, retired, confirmed):
    threads = {message.get("thread_id") for message in journal}
    candidates = {row.message_id: row.sender for row in pending if row.kind == "question" and row.answer is None
                  and (row.forward_id is None or confirmed and row.forward_id not in threads)}
    decisions = {row.message_id for row in pending}
    candidates.update((message["id"], sender_of(message)) for message in journal
                      if message.get("type") in QUESTION_TYPES and message["id"] not in decisions)
    superseded = store.supersede(retired(candidates)) if candidates else set()
    for question in superseded:
        log(f"fleet loop: mail {question}: superseded")
    return superseded


def _settle_stranded(store, log, journal, pending, canonical, retired):
    stranded = {row.message_id: row for row in pending if row.kind == "question"
                and (row.answer is not None or row.forward_id is not None) and canonical(row.sender) is None}
    stranded = {question: stranded[question] for question in retired({q: row.sender for q, row in stranded.items()})
                if question in stranded} if stranded else {}
    settled = store.settle_stranded({question: row.forward_id for question, row in stranded.items()})
    for question, (replies, stored, forward_id) in settled.items():
        outcome = f"; undeliverable reply {', '.join(replies)} dropped" if replies else ""
        outcome += f"; stored answer undeliverable (forward {forward_id})" if stored else ""
        log(f"fleet loop: mail {question}: its sender is gone; superseded{outcome}")
    return set(settled), {reply for replies, _, _ in settled.values() for reply in replies}


def check_mail(orca, store, log=print, *, now=time, answered=None, asked=None,
               intake=True, canonical=_plain, accepts=lambda _: True, relay=_inline, retired=None, confirmed=True):
    read_ok = not intake or intake_mail(orca, store, log) is not None
    try:
        journal, pending = store.journaled(), store.list_decisions()
        if retired is not None:
            superseded = _supersede(store, log, journal, pending, retired, confirmed and read_ok)
            journal = [message for message in journal if message["id"] not in superseded]
            pending = [decision for decision in pending if decision.message_id not in superseded]
            settled, replies = (_settle_stranded(store, log, journal, pending, canonical, retired)
                                if confirmed and read_ok else (set(), set()))
            journal = [message for message in journal if message["id"] not in replies]
            pending = [decision for decision in pending if decision.message_id not in settled]
    except (AccountsStoreError, StoreError) as error:
        log(f"fleet loop: mail read failed: {error}")
        return None
    forwarded = {decision.forward_id: decision for decision in pending if decision.forward_id}
    awaiting = any(decision.forward_id is None for decision in pending)
    inbox = {}
    for message in journal:
        pile, sender = _route(message, forwarded, awaiting)
        if pile != "wait":
            asker = None if sender is None else canonical(sender)
            inbox.setdefault(asker, []).append(("notice" if pile == "answer" and sender is None else pile, message))
    view = bound_stops(store.path)
    clock = view.now if view is not None else now
    adopted = adopt_unleased(inbox, accepts, view, sender_of) | unleased_pending(pending, canonical, accepts)
    owner = partial(_asker, canonical)
    askers = set(inbox) | {owner(decision) for decision in pending if _relayable(decision)}
    if adopted and accepts(None):
        askers.add(None)
    stop_ids = {message["id"] for items in inbox.values() for _, message in items if stop_message(message)}
    stop_ids.update(decision.message_id for decision in pending
                    if decision.kind == "question" and decision.forward_id is None and decision.answer is None
                    and stop_text(decision.subject, decision.body))
    context = (orca, store, log, answered, asked, clock, view, stop_ids)
    works = {asker: (lambda asker=asker: _receipts(store, log, clock, inbox.get(asker, ()))
                     and _deliver(context, lambda decision: _relayable(decision) and (
                         owner(decision) == asker or (asker is None and decision.message_id in adopted))))
             for asker in askers if accepts(asker)}
    affected = relay(works) - {None}
    return affected if read_ok else None


def _deliver(context, mine):
    orca, store, log, answered, asked, clock, view, stop_ids = context
    try:
        current = store.list_decisions()
    except AccountsStoreError as error:
        log(f"fleet loop: mail read failed: {error}")
        return False
    clean = True
    for decision in filter(mine, current):
        try:
            if decision.forward_id is None and decision.answer is None and suppress(
                    decision, view, store, clock(), stop_ids):
                silence(store, decision)
                continue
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
                    if error.code not in {"dispatch_inactive", "consumer_fenced"}:
                        raise
                    reason = "has finished" if error.code == "dispatch_inactive" else "was fenced"
                    log(f"fleet loop: mail {decision.message_id}: its sender {reason}; answer not relayed")
                    undelivered = decision.answer
                if (answered and decision.kind == "question"
                        and not answered(decision.message_id, decision.sender, undelivered)):
                    log(f"fleet loop: mail {decision.message_id}: no lease took the answer; it waits for the next check")
                    clean = False
                    continue
                store.resolve(decision.message_id)
            elif decision.forward_id is None:
                _forward(orca, store, log, decision, clock, view, stop_ids)
        except Exception as error:
            clean = False
            log(f"fleet loop: mail {decision.message_id}: {type(error).__name__}: {error}")
    return clean


def _forward_request(decision, terminal):
    return f"fleet:mail:forward:{decision.message_id}:{terminal}"


def _forward(orca, store, log, decision, clock, view, stop_ids):
    accounts = AccountsStore(store.path)
    record = registration(accounts)
    registered = record.get("terminal")
    terminal = store.forward_target(decision.message_id, registered)
    if registered and terminal and terminal != registered:
        status = orca.mail_receipt(_forward_request(decision, terminal))
        receipt = status.get("receipt") or {}
        sent = (receipt.get("message") or {}).get("id") or receipt.get("messageId")
        if status.get("state") == "completed" and sent:
            store.mark_forwarded(decision.message_id, sent)
            note_forward(store, decision, view, clock(), stop_ids)
            return
        if status.get("state") != "absent":
            raise OrcaError(f"waiting for the forward receipt from {terminal}")
        store.release_forward(decision.message_id, terminal)
        terminal = store.forward_target(decision.message_id, registered)
    if terminal:
        try:
            forward_id = orca.send_mail(
                to=terminal, kind="question",
                subject=f"{decision.kind.capitalize()} from {decision.sender}: {decision.subject}",
                body=decision.body, request=_forward_request(decision, terminal))
        except OrcaError as error:
            if error.code not in TERMINAL_GONE:
                raise
            store.release_forward(decision.message_id, terminal)
            if record.get("terminal") == terminal:
                forget(accounts, record)
        else:
            store.mark_forwarded(decision.message_id, forward_id)
            note_forward(store, decision, view, clock(), stop_ids)
            return
    log_waiting(store, decision, log)


def overdue_question(decision, now):
    if (decision.kind == "question" and decision.forward_id is None and decision.answer is None
            and now - decision.received_at > 600):
        return f"Question from {decision.sender} is still waiting to be forwarded"
    return None


def sender_of(message):
    return _payload(message).get("dispatchId") or message.get("from_handle") or message.get("from") or "unknown"
