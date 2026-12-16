from collections import defaultdict
from dataclasses import dataclass, field

from fleet.loop.mail import overdue_question
from fleet.store.accounts import AccountsStoreError


@dataclass
class Questions:
    hold: dict = field(default_factory=dict)
    open: dict = field(default_factory=dict)
    answered: set = field(default_factory=set)
    delivery: str | None = None
    unknown: bool = False


def question_sample(store, decisions, now):
    try:
        mail = {} if decisions is None else {row.message_id: row for row in decisions.list_decisions()}
    except AccountsStoreError:
        mail = {}
    by_issue = defaultdict(Questions)
    for owner in store.attention_holds():
        item = by_issue[owner["issue"]]
        item.hold = owner
        if owner["closed"] and owner["current_owner"]:
            item.answered.add(owner["question"])
    for lease in store.list_leases():
        item = by_issue[lease.issue]
        saved, asked = store.question_ids(lease)
        item.answered.update(saved)
        if saved:
            item.delivery = "saved"
        for key in asked:
            message = mail.get(key)
            if message and message.sender.removeprefix("dispatch:") not in (lease.session.dispatch, lease.session.terminal):
                message = None
            if message and message.answer is not None:
                item.answered.add(key)
                item.delivery = "relay"
                continue
            overdue = overdue_question(message, now) if message else None
            item.open[key] = f"{overdue}. {message.body}" if overdue else message.body if message else None
        if lease.wake:
            item.delivery = item.delivery or lease.wake["state"]
    held = store.question_holds()
    waiting = {number: {"questions": [{"id": key, "text": item.open[key]} for key in sorted(item.open)],
                        "question_hold": number in held}
               for number, item in by_issue.items() if item.open or number in held}
    return waiting, by_issue


def attention(row, repo, item):
    decisions = []
    linked = item.hold.get("question")
    if linked in item.open:
        decisions.append({"id": linked, "text": item.open[linked]})
    refs = [{"repository": ((ref.get("repository") or {}).get("nameWithOwner") or repo).casefold(),
             "number": ref["number"]} for ref in row.get("blocked_by") or [] if ref["state"] == "OPEN"]
    if decisions:
        state = "operator"
    elif item.open:
        state = "orchestrator"
    elif refs:
        state = "waiting"
    elif item.answered or item.delivery:
        state = "answered"
    else:
        state = "none"
    return row | {"attention": {"state": state, "decisions": decisions, "blockers": refs, "delivery": item.delivery}}
