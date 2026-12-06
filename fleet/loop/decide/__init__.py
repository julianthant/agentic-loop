"""Turns tickets and leases into start, prompt and restart actions; executes nothing."""

from dataclasses import dataclass

PROMPT_AGE = 10 * 60
DEAD_AGE = 15 * 60
HOLD_LABEL = "later"
HOLD_STATE = "Needs you"
TICKET_TYPES = ("Task", "Bug")  # issue types that are work; a Feature parent or untyped issue never starts


@dataclass(frozen=True)
class Ticket:
    """One issue as tracking reads it; ceiling_files are its over-ceiling files when the project declares ceilings."""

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


@dataclass(frozen=True)
class Action:
    kind: str  # start, prompt, restart or release
    issue: int
    role: str
    attempt: int
    tier: str

    @property
    def key(self):
        return (self.issue, self.role, self.attempt)


def decide(tickets, leases, now):
    """Return the actions for one loop check; now is Unix seconds."""
    tickets = list(tickets)
    closed = {ticket.issue for ticket in tickets if not ticket.open}
    actions = [_release_action(lease) for role in ("advisor", "reviewer", "coder")
               for lease in leases if lease.issue in closed and lease.role == role]
    open_tickets = {ticket.issue: ticket for ticket in tickets if ticket.open}
    leases = [lease for lease in leases if lease.issue in open_tickets]
    live = {lease.issue for lease in leases if now - lease.updated_at < DEAD_AGE}
    busy_files = set().union(*(open_tickets[issue].ceiling_files for issue in live))
    # A dead coder is restarted, never started again; a dead reviewer blocks nothing.
    coders = [lease for lease in leases if lease.role == "coder"]
    advisors_to_release = [lease for lease in leases
                           if lease.role == "advisor" and held_or_nonwork(open_tickets[lease.issue])]
    closing_advisors = {lease.issue for lease in advisors_to_release}
    actions += [_release_action(lease) for lease in advisors_to_release]
    actions += [action for lease in coders if lease.issue not in closing_advisors
                if (action := _coder_action(open_tickets[lease.issue], lease, now))]
    taken = live | {lease.issue for lease in coders}
    for issue, ticket in sorted(open_tickets.items()):
        if _ready(ticket, taken, busy_files):
            actions.append(Action("start", issue, "coder", 0, ticket.tier))
            busy_files |= ticket.ceiling_files
    return actions


def _ready(ticket, taken, busy_files):
    return (
        ticket.card == "Todo"
        and not held_or_nonwork(ticket)
        and ticket.milestone is not None
        and not ticket.open_blockers
        and ticket.issue not in taken
        and not ticket.ceiling_files & busy_files
    )


def held_or_nonwork(ticket):
    return ticket.type not in TICKET_TYPES or HOLD_LABEL in ticket.labels or ticket.agent_state == HOLD_STATE


def _coder_action(ticket, lease, now):
    age = now - lease.updated_at
    tier = lease.session.tier
    if held_or_nonwork(ticket):
        return _release_action(lease)
    if age < DEAD_AGE:
        if age >= PROMPT_AGE and lease.prompted_at is None:
            return Action("prompt", lease.issue, lease.role, lease.restarts, tier)
        return None
    return Action("restart", lease.issue, lease.role, lease.restarts + 1, tier)


def _release_action(lease):
    return Action("release", lease.issue, lease.role, lease.restarts, lease.session.tier)
