"""Turns tickets and leases into start, prompt and restart actions; executes nothing."""

from dataclasses import dataclass

from fleet.config.machine import DEFAULT_TIERS

PROMPT_AGE = 10 * 60
DEAD_AGE = 15 * 60
RESTARTS_PER_TIER = 3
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
    kind: str  # start, prompt or restart
    issue: int
    role: str
    attempt: int
    tier: str
    needs_decision: bool = False

    @property
    def key(self):
        return (self.issue, self.role, self.attempt)


def decide(tickets, leases, now, tiers=tuple(DEFAULT_TIERS)):
    """Return the actions for one loop check; now is Unix seconds and tiers run lowest first."""
    open_tickets = {ticket.issue: ticket for ticket in tickets if ticket.open}
    leases = [lease for lease in leases if lease.issue in open_tickets]
    live = {lease.issue for lease in leases if now - lease.updated_at < DEAD_AGE}
    busy_files = set().union(*(open_tickets[issue].ceiling_files for issue in live))
    # A dead coder is restarted, never started again; a dead reviewer blocks nothing.
    coders = [lease for lease in leases if lease.role == "coder"]
    actions = [_coder_action(lease, open_tickets[lease.issue], now, tiers) for lease in coders]
    actions = [action for action in actions if action]
    taken = live | {lease.issue for lease in coders}
    for issue, ticket in sorted(open_tickets.items()):
        if _ready(ticket, taken, busy_files):
            actions.append(Action("start", issue, "coder", 0, ticket.tier))
            busy_files |= ticket.ceiling_files
    return actions


def _ready(ticket, taken, busy_files):
    return (
        ticket.card == "Todo"
        and ticket.type in TICKET_TYPES
        and ticket.milestone is not None
        and not ticket.open_blockers
        # The operator holds a ticket with the label or the card state; a hand start skips this check.
        and HOLD_LABEL not in ticket.labels
        and ticket.agent_state != HOLD_STATE
        and ticket.issue not in taken
        and not ticket.ceiling_files & busy_files
    )


def _coder_action(lease, ticket, now, tiers):
    age = now - lease.updated_at
    tier = lease.session.tier
    if age < DEAD_AGE:
        if age >= PROMPT_AGE and lease.prompted_at is None:
            return Action("prompt", lease.issue, lease.role, lease.restarts, tier)
        return None
    attempt = lease.restarts + 1
    if attempt % RESTARTS_PER_TIER or (ticket.head and ticket.head != lease.commit):
        return Action("restart", lease.issue, lease.role, attempt, tier)
    position = tiers.index(tier) if tier in tiers else len(tiers) - 1
    if position == len(tiers) - 1:
        return Action("restart", lease.issue, lease.role, attempt, tier, needs_decision=True)
    return Action("restart", lease.issue, lease.role, attempt, tiers[position + 1])
