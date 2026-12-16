import json
import re

from fleet.loop.escalation import trusted
from fleet.store.landing import GATE_DONE, GATE_ROUND

GATE_PENDING = "gate pending: "


def gate_pending(gate, comments, head):
    if not gate:
        return None
    name = re.escape(gate).replace(r"\ ", "[ -]")
    gate_label = rf"(?:{name} )?gate"
    target = r"(?:[\w-]+ head |head |commit )?([0-9a-f]{7,40})"
    ending = r"(?: \([^()]*\))?(?:\.|:?$)"
    clear = re.compile(rf"(?:the )?{gate_label} cleared(?: (?:for|at|on)|:)? {target}(?:(?: and|[.;,]) carries to {target})?{ending}", re.IGNORECASE)
    carry = re.compile(rf"(?:the )?cleared {gate_label} carries to {target}{ending}", re.IGNORECASE)
    saw_clearance = False
    for comment in trusted(comments):
        if not comment["body"].startswith("Ruling:"):
            continue
        lines = comment["body"].removeprefix("Ruling:").replace("**", "").replace("`", "").splitlines()
        for line in lines:
            line = line.strip()
            match = clear.match(line)
            if match:
                saw_clearance = True
            elif saw_clearance:
                match = carry.match(line)
            if match and any(sha and head.startswith(sha.lower()) for sha in match.groups()):
                return None
    return f"{GATE_PENDING}{gate} (head {head[:10]})"


def update_gate(store, state, row, gate):
    reason = gate_pending(gate, row.get("comments") or [], state.head_sha)
    if reason == state.blocked:
        return state
    store.hold_round(state, reason, replace=state.blocked)
    return store.ticket_round(*state.key)


def is_gate_round(state):
    return state.source == "gate" or (state.state == "landing_retry" and str(state.notes).startswith(GATE_ROUND))


def gate_record(gate, run, correction):
    return json.dumps(correction | {"gate": gate, "run": [run["id"], run.get("run_attempt")] if run else None})


def queued_gate(state):
    try:
        record = json.loads(state.failure) if state.failure else {}
    except ValueError:
        return {}
    return record if isinstance(record, dict) and "gate" in record else {}


def handed_back_at(state):
    notes = str(state.notes)
    if not notes.startswith(GATE_DONE):
        return None
    try:
        return float(notes.removeprefix(GATE_DONE))
    except ValueError:
        return None


def landing_ci_allowed(state):
    return not state.blocked or (state.state == "landing" and state.blocked.startswith(GATE_PENDING)
                                 and handed_back_at(state) is None)


def gate_held(loop, state):
    at = handed_back_at(state)
    return at is not None and loop.clock() - at <= loop.machine.get("gate_hold_minutes", 120) * 60


def gate_round_notes(state, gate):
    return (f"{GATE_ROUND}run the {gate} gate once on head {state.head_sha}, the merged head that is about to land. "
            "Do not change the branch. Record the proof, post the acceptance results, clear the gate "
            f"through fleet ask, then run fleet done --pushed {state.head_sha} with no new commit.")
