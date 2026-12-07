import json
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


def check_mail(orca, store, log=print, *, now=time, tab=ORCHESTRATOR_TAB, answered=None, asked=None):
    try:
        request = store.read_request(f"fleet:mail:read:{uuid4()}")
        batch = orca.read_mail(request=request)
    except (OrcaError, AccountsStoreError) as error:
        log(f"fleet loop: mail read failed: {error}")
        return False
    forwarded_kinds = {decision.forward_id: decision.kind for decision in store.list_decisions() if decision.forward_id}
    stored = clean = True
    for message in batch:
        try:
            pile = sort_mail(message, forwarded_kinds)
            if pile == "forward":
                kind = "question" if message.get("type") == "question" else "failed report"
                store.add(Decision(message["id"], kind, _sender(message), message.get("subject") or "",
                                   message.get("body") or "", now()))
                if asked and kind == "question" and not asked(message["id"], _sender(message)):
                    clean = False
            elif pile == "answer":
                thread = message["thread_id"]
                if forwarded_kinds[thread] in WORKER_MAIL_KINDS:
                    store.record_answer(thread, message.get("body") or "")
                else:
                    log(f"fleet loop: mail {message.get('id')}: ignored reply to a loop notification")
            else:
                log(f"fleet loop: mail {message.get('id')} ({message.get('type')} from {_sender(message)}): dropped")
        except Exception as error:
            stored = stored and not isinstance(error, AccountsStoreError)
            clean = False
            log(f"fleet loop: mail {message.get('id')}: {type(error).__name__}: {error}")
    if not stored:
        return False
    store.close_read(request)
    orchestrator = None
    for decision in store.list_decisions():
        try:
            if decision.answer is not None:
                if decision.kind not in WORKER_MAIL_KINDS:
                    continue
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
                    continue
                store.resolve(decision.message_id)
            elif decision.forward_id is None:
                orchestrator = orchestrator or orca.find_tab(tab)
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
