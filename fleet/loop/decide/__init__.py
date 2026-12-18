from dataclasses import dataclass

from fleet.loop.decide.liveness import liveness_action
from fleet.store import lease_occupied

PROMPT_AGE = 10 * 60
DEAD_AGE = 15 * 60
HOLD_LABEL = "held"
HOLD_LABELS = frozenset({HOLD_LABEL, "later", "failed"})
HOLD_STATE = "Needs you"
TICKET_TYPES = ("Task", "Bug")


@dataclass(frozen=True)
class Ticket:

    issue: int
    open: bool
    card: str | None
    milestone: str | None
    open_blockers: tuple = ()
    tier: str = "normal"
    head: str | None = None
    ceiling_files: frozenset = frozenset()
    labels: frozenset = frozenset()
    agent_state: str | None = None
    type: str | None = None
    blocker_refs: tuple = ()
    start_problem: str | None = None
    queue_rank: int | None = None


@dataclass(frozen=True)
class Action:
    kind: str
    issue: int
    role: str
    attempt: int
    tier: str

    @property
    def key(self):
        return (self.issue, self.role, self.attempt)


def decide(tickets, leases, now, waiting=frozenset(), answered=frozenset(), *, generating_cap=None,
           linked=frozenset()):
    tickets = list(tickets)
    closed = {ticket.issue for ticket in tickets if not ticket.open}
    actions = [_release_action(lease) for role in ("advisor", "reviewer", "coder")
               for lease in leases if lease.issue in closed and lease.role == role]
    open_tickets = {ticket.issue: ticket for ticket in tickets if ticket.open}
    leases = [lease for lease in leases if lease.issue in open_tickets]
    live = {lease.issue for lease in leases
            if lease_occupied(lease.harness, lease.updated_at, now, DEAD_AGE) or waiting_on(lease, waiting)}
    busy_files = set().union(*(open_tickets[issue].ceiling_files for issue in live))
    coders = [lease for lease in leases if lease.role == "coder"]
    advisors_to_release = [lease for lease in leases
                           if lease.role == "advisor" and held_or_nonwork(open_tickets[lease.issue], linked)]
    closing_advisors = {lease.issue for lease in advisors_to_release}
    actions += [_release_action(lease) for lease in advisors_to_release]
    actions += [action for lease in coders if lease.issue not in closing_advisors
                if (action := _coder_action(open_tickets[lease.issue], lease, now, waiting, answered, generating_cap,
                                                   linked))]
    taken = live | {lease.issue for lease in coders}
    for ticket in sorted(open_tickets.values(), key=lambda t: (t.queue_rank is None, t.queue_rank, t.issue)):
        issue = ticket.issue
        if _ready(ticket, taken, busy_files):
            actions.append(Action("start", issue, "coder", 0, ticket.tier))
            busy_files |= ticket.ceiling_files
    return actions


def _ready(ticket, taken, busy_files):
    return (
        ticket.card == "Todo" and not ticket.start_problem
        and not held_or_nonwork(ticket)
        and ticket.milestone is not None
        and not ticket.open_blockers
        and ticket.issue not in taken
        and not ticket.ceiling_files & busy_files
    )


def held_or_nonwork(ticket, linked=frozenset()):
    return (ticket.type not in TICKET_TYPES or not HOLD_LABELS.isdisjoint(ticket.labels)
            or ticket.agent_state == HOLD_STATE and ticket.issue not in linked)


def release_reason(ticket):
    if not ticket.open or ticket.type not in TICKET_TYPES or not HOLD_LABELS.isdisjoint(ticket.labels):
        return "hold"
    return "needs you" if ticket.agent_state == HOLD_STATE else None


def _coder_action(ticket, lease, now, waiting, answered, generating_cap, linked):
    if held_or_nonwork(ticket, linked):
        return _release_action(lease)
    if lease.issue in answered:
        return Action("restart", lease.issue, lease.role, lease.restarts + 1, lease.session.tier)
    if waiting_on(lease, waiting) and not lease.exited:
        return None
    kind = liveness_action(lease, now, PROMPT_AGE, DEAD_AGE, generating_cap)
    if kind is None:
        return None
    return Action(kind, lease.issue, lease.role, lease.restarts + (kind == "restart"), lease.session.tier)


def waiting_on(lease, waiting):
    return bool({lease.session.dispatch, lease.session.terminal} & waiting)


def _release_action(lease):
    return Action("release", lease.issue, lease.role, lease.restarts, lease.session.tier)
