"""Reads the Run's mail each check and passes on only what needs a decision.

A question or a failed final report is re-sent to the orchestrator's tab and listed; the
orchestrator's reply comes back to this Run, so the loop relays it to the sender and the item
leaves the list. Everything else is logged and dropped. Each send carries a retry-request key
derived from the original message, so a repeat after a crash or restart replays it instead.
"""

import json
from time import time
from uuid import uuid4

from fleet.accounts.usage import sign_in_refused
from fleet.orca import OrcaError
from fleet.store import Decision
from fleet.store.accounts import AccountsStoreError

ORCHESTRATOR_TAB = "orchestrator"
# Orca tells an asking worker to decide for itself once the question is read by a tab that runs no agent,
# as the loop's tab is, and has no setting to stop it; so the relayed answer says it wins.
SUPERSEDES = ("The orchestrator's answer to your question follows. It replaces any decision you made yourself "
              "after Orca said your coordinator stopped: act on it and undo what it contradicts.")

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
    """Return the pile for one message: forward, answer or drop.

    forward_ids holds the ids of the loop's own forwards; a message in one of their threads is
    the orchestrator's answer, whatever its type.
    """
    thread = message.get("thread_id")
    if thread in forward_ids and thread != message.get("id"):
        return "answer"
    if message.get("type") == "question":
        return "forward"
    if message.get("type") == "worker_done" and _payload(message).get("outcome") == "failed":
        return "forward"
    return "drop"


def check_mail(orca, store, log=print, *, now=time, tab=ORCHESTRATOR_TAB, on_sign_in=None):
    """Read one batch, record it, then do every forward and relay the store still owes."""
    # Orca marks a batch handled when it is read; the read key stays open until the batch is
    # stored, so a crash in between replays the same batch on the next check.
    request = store.read_request(f"fleet:mail:read:{uuid4()}")
    batch = orca.read_mail(request=request)
    forward_ids = {decision.forward_id for decision in store.list_decisions() if decision.forward_id}
    stored = True
    for message in batch:
        try:
            pile = sort_mail(message, forward_ids)
            if pile == "forward":
                kind = "question" if message.get("type") == "question" else "failed report"
                store.add(Decision(message["id"], kind, _sender(message), message.get("subject") or "",
                                   message.get("body") or "", now()))
            elif pile == "answer":
                store.record_answer(message["thread_id"], message.get("body") or "")
            elif (on_sign_in and message.get("type") == "escalation"
                  and isinstance(dispatch := _payload(message).get("dispatchId"), str) and dispatch
                  and sign_in_refused(f"{message.get('subject', '')}\n{message.get('body', '')}")):
                on_sign_in(dispatch)
            else:
                log(f"fleet loop: mail {message.get('id')} ({message.get('type')} from {_sender(message)}): dropped")
        except Exception as error:  # one message's failure never loses the rest of the batch
            stored = stored and not isinstance(error, AccountsStoreError)  # a store failure replays the batch
            log(f"fleet loop: mail {message.get('id')}: {type(error).__name__}: {error}")
    if not stored:
        return  # the batch replays next check; relaying now would act on a half-stored batch
    store.close_read(request)
    orchestrator = None
    for decision in store.list_decisions():
        try:
            if decision.answer is not None:
                try:
                    orca.reply(decision.message_id, f"{SUPERSEDES}\n\n{decision.answer}",
                               request=f"fleet:mail:relay:{decision.message_id}")
                except OrcaError as error:
                    if error.code != "dispatch_inactive":
                        raise
                    log(f"fleet loop: mail {decision.message_id}: its sender has finished; answer not relayed")
                store.resolve(decision.message_id)
            elif decision.forward_id is None:
                orchestrator = orchestrator or orca.find_tab(tab)
                if orchestrator is None:
                    log(f"fleet loop: no tab titled {tab}; {decision.message_id} waits for the next check")
                    continue
                forward_id = orca.send_mail(
                    # Orca takes escalations only from a Dispatch, so a failed report goes as a question too.
                    to=orchestrator, kind="question",
                    subject=f"{decision.kind.capitalize()} from {decision.sender}: {decision.subject}",
                    body=decision.body, request=f"fleet:mail:forward:{decision.message_id}:{orchestrator}")
                # shortcut: a crash between this send and its record loses an answer that arrives in
                # between, and the item stays listed; record answers by thread if that ever happens.
                store.mark_forwarded(decision.message_id, forward_id)
        except Exception as error:  # one item's failure never holds up the others; the next check retries it
            log(f"fleet loop: mail {decision.message_id}: {type(error).__name__}: {error}")


def _sender(message):
    return _payload(message).get("dispatchId") or message.get("from_handle") or message.get("from") or "unknown"
