import re
from collections import defaultdict
from dataclasses import dataclass, field
from functools import cache

from fleet.loop.decide import HOLD_LABELS, HOLD_STATE, approval
from fleet.loop.mail import overdue_question
from fleet.loop.run._dependency_wait import PERSON_STEP, dependency_refs, ref_names
from fleet.loop.run.backstop import SETTLED_WAIT_SECONDS, round_waits, settle_key
from fleet.loop.run.gates import GATE_PENDING, handed_back_at
from fleet.store.accounts import AccountsStoreError
from fleet.store.answer_prompts import settled_waits, wait_question


@dataclass
class Questions:
    hold: dict = field(default_factory=dict)
    open: dict = field(default_factory=dict)
    asked: list = field(default_factory=list)
    answered: set = field(default_factory=set)
    delivery: str | None = None
    unknown: bool = False
    settled: bool = False
    gate: str | None = None


def question_sample(store, leases, decisions, now):
    try:
        mail = {} if decisions is None else {row.message_id: row for row in decisions.list_decisions()}
    except AccountsStoreError:
        mail = {}
    by_issue = defaultdict(Questions)
    for issue in store.answered_parks():
        by_issue[issue].settled = True
    for owner in store.attention_holds():
        item = by_issue[owner["issue"]]
        item.hold = owner
        item.unknown = owner["unsettled"] or bool(owner["question"] and not owner["current_owner"])
        if owner["closed"] and owner["current_owner"]:
            item.answered.add(owner["question"])
    for lease in leases:
        item = by_issue[lease.issue]
        if lease.role == "coder":
            item.asked = store.coder_questions(lease.issue, lease.session.dispatch, lease.session.terminal)
        saved, asked = store.question_ids(lease)
        item.answered.update(saved)
        if saved:
            item.delivery = "saved"
        for key in asked:
            message = mail.get(key)
            if message and (message.kind not in ("question", "stop") or message.sender.removeprefix("dispatch:") not in
                            (lease.session.dispatch, lease.session.terminal)):
                message = None
            if message is None:
                item.unknown = True
            if message and message.answer is not None:
                item.answered.add(key)
                item.delivery = "relay"
                continue
            text = message.body if message else None
            if message and (overdue := overdue_question(message, now)):
                text = f"{overdue}. {text}"
            item.open[key] = text
        if lease.wake:
            item.delivery = item.delivery or lease.wake["state"]
    for item in by_issue.values():
        linked = item.hold.get("question")
        if linked and linked not in item.open and linked not in item.answered:
            item.unknown = True
    held = store.question_holds()
    waiting = {number: {"questions": [{"id": key, "text": item.open[key]} for key in sorted(item.open)],
                        "question_hold": number in held}
               for number, item in by_issue.items() if item.open or number in held}
    return waiting, by_issue


def wait_reasons(row):
    card = row.get("card") or {}
    step = ((card.get("step") or {}).get("text") or "").replace("`", " ").strip()
    blocked = ((row.get("round") or {}).get("blocked") or "").replace("`", " ").strip()
    return blocked, step


def deferred(row, item, reasons):
    status = ((row.get("card") or {}).get("status") or {}).get("name")
    labelled = any(label.get("name") in HOLD_LABELS for label in row.get("labels") or [])
    busy = row["leases"] or row.get("round") or item.open or item.unknown or item.gate or approval.WAIT in reasons
    return item.hold.get("kind") == "operator" and status == "Held" and labelled and not busy


def operator_decisions(row, item, reasons):
    if deferred(row, item, reasons):
        return []
    step = reasons[1]
    card = row.get("card") or {}
    hold = item.hold
    linked = hold.get("question")
    decisions = []
    if linked in item.open:
        decisions.append({"id": linked, "text": item.open[linked]})
    elif hold.get("kind") == "operator":
        decisions.append({"id": f"hold:{hold['op']}", "text": step or None})
    elif not hold and not item.settled and (card.get("stage") or {}).get("name") == HOLD_STATE:
        decisions.append({"id": "card", "text": step or None})

    if item.gate:
        decisions.append({"id": f"gate:{item.gate}", "text": item.gate})
    if approval.WAIT in reasons:
        decisions.append({"id": f"gate:{approval.WAIT}", "text": approval.WAIT})
    if not (decisions or hold or item.answered or item.delivery or item.settled or item.unknown):
        redirected = (row.get("round") or {}).get("waits_on") and not row["leases"]
        for reason in (reasons[:1] if redirected else reasons):
            if PERSON_STEP.match(reason) and not re.match(r"Waiting on:\s*orchestrator\b", reason, re.I):
                asked = "".join(f" (asked in {question['id']})" for question in wait_question(reason, item.asked)
                                if question["id"].startswith("msg_"))
                decisions.append({"id": f"wait:{reason}", "text": reason + asked})
                break
    return decisions


def dependencies(row, repo, lookup, step):
    refs = {(ref["repository"], ref["number"]) for ref in (row.get("round") or {}).get("waits_on", [])}
    refs.update(dependency_refs(step, repo, row["number"]))
    linked = {(((ref.get("repository") or {}).get("nameWithOwner") or repo).casefold(), ref["number"]):
              ref["state"].casefold() for ref in row.get("blocked_by") or []}
    unknown = False
    blockers = []
    for key in sorted(refs | linked.keys()):
        state = linked[key] if key in linked else lookup(key)
        if state == "open":
            blockers.append({"repository": key[0], "number": key[1]})
        elif state != "closed":
            unknown = True
    return blockers, unknown


def resolved_wait(row, repo, step):
    card = row.get("card") or {}
    if ((card.get("status") or {}).get("name") not in ("Blocked", "Waiting")
            or (card.get("stage") or {}).get("name") == HOLD_STATE or row.get("round")
            or row.get("leases") or row.get("waiting") or row.get("assignment")):
        return None
    labels = {label["name"].casefold() for label in row.get("labels") or []}
    if labels & HOLD_LABELS or any(name.startswith("wait:") and name != "wait:ticket" for name in labels):
        return None
    links = row.get("blocked_by")
    if not links or any(ref.get("state") != "CLOSED" for ref in links):
        return None
    closed = {(((ref.get("repository") or {}).get("nameWithOwner") or repo).casefold(), ref["number"])
              for ref in links}
    clause, _, remaining = step.partition(";")
    match = re.fullmatch(r"Waiting on:\s*(?:issue|ticket):\s*#?(\d+) in ([\w.-]+(?:/[\w.-]+)?)", clause, re.I)
    if match:
        project = match[2].casefold()
        refs = {key for key in closed if key[1] == int(match[1]) and project in (key[0], key[0].split("/")[-1])}
        if len(refs) != 1:
            return None
    elif re.fullmatch(r"Waiting for (?:[\w.-]+/[\w.-]+)?#\d+(?:, (?:[\w.-]+/[\w.-]+)?#\d+)*", clause, re.I):
        refs = dependency_refs("Waiting on: " + clause[len("Waiting for "):], repo)
    elif re.fullmatch(r"Waiting on:\s*(?:(?:issue|ticket):\s*#?\d+|(?:[\w.-]+/[\w.-]+)?#\d+)", clause, re.I):
        refs = dependency_refs(clause, repo)
    else:
        return None
    if refs and refs <= closed:
        return {"closed": ref_names(repo, refs), "remaining": remaining.strip()}
    return None


def attention(row, repo, item, sources, lookup):
    pull = row.get("pull_request") or {}
    if row.get("state") == "closed" or pull.get("merged_at") or pull.get("state") == "MERGED":
        return row | {"attention": {"state": "none", "decisions": [], "blockers": [], "delivery": None}}
    outdated = bool(row.get("blocked_by_stale") or any(stale(sources[key]) for key in ("issues", "issue_details", "pulls")))
    reasons = wait_reasons(row)
    resolved = None if outdated or item.hold else resolved_wait(row, repo, reasons[1])
    step = resolved["remaining"] if resolved else reasons[1]
    refs, missing = ([], False) if outdated else dependencies(row, repo, lookup, step)
    decisions = operator_decisions(row, item, reasons)
    if outdated:
        state = "stale"
    elif decisions:
        state = "operator"
    elif item.unknown or missing:
        state = "unknown"
    elif item.open:
        state = "orchestrator"
    elif refs:
        state = "waiting"
    elif item.answered or item.delivery or item.settled:
        state = "answered"
    elif any(re.match(r"Waiting on:\s*orchestrator\b", reason, re.I) for reason in reasons):
        state = "orchestrator"
    elif any(label.get("name") == "wait:operator" for label in row.get("labels") or []):
        state = "unknown"
    else:
        state = "none"
    if resolved and state == "none":
        row = row | {"resolved_wait": resolved}
    return row | {"attention": {"state": state, "decisions": decisions, "blockers": refs, "delivery": item.delivery}}


def stale(sample):
    return sample.get("stale") or sample.get("restored") or sample.get("error") or sample.get("data") is None


def attention_sample(tracking, repo, sources, whole, states, leases, now):
    names = {name.casefold(): name for name in tracking.projects}
    try:
        settled = settled_waits(tracking.decisions, now - SETTLED_WAIT_SECONDS, now) if tracking.decisions else {}
    except AccountsStoreError:
        settled = None

    @cache
    def lookup(key):
        name, number = names.get(key[0]), key[1]
        if name is None:
            return None
        sample = (sources if whole and name == repo else tracking.poller.issue_snapshot(name, number)[0])["issues"]
        if not stale(sample):
            return (sample["data"].get(number) or {}).get("state")

    def project(row, item):
        number = row["number"]
        state = states.get(number)
        if state and state.blocked and state.blocked == (row.get("round") or {}).get("blocked"):
            if state.blocked.startswith(GATE_PENDING) and handed_back_at(state) is not None:
                item.gate = state.blocked
            key = settle_key(repo, {"issue": number, "tier": state.tier, "condition": "ci-round", "at": state.updated_at})
            if settled is None:
                item.unknown = True
            elif key in settled and settled[key] == round_waits([row], states, leases)[number]:
                item.settled = True
        return attention(row, repo, item, sources, lookup)

    return project
