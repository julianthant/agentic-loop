from dataclasses import dataclass, field

from fleet.loop.run import step_actions, step_failures, step_leases, step_rounds


@dataclass
class ProjectCheck:
    loop: object
    project: object
    rows: list
    leases: list
    seats: list
    accounts: list
    switching: set
    moves: dict
    last_calls: dict
    now: float
    snapshots: dict
    tickets: dict = field(default_factory=dict)
    infos: dict = field(default_factory=dict)
    states: dict = field(default_factory=dict)
    parked: dict = field(default_factory=dict)
    closing: list = field(default_factory=list)
    unprobed: object = None
    active: list = field(default_factory=list)
    parked_issues: set = field(default_factory=set)
    answered: set = field(default_factory=set)
    pending: list = field(default_factory=list)
    planned_rounds: list = field(default_factory=list)
    round_flags: list = field(default_factory=list)
    planned: list = field(default_factory=list)
    held_starts: set = field(default_factory=set)
    flags: list = field(default_factory=list)
    leases_by_key: dict = field(default_factory=dict)
    idle: list = field(default_factory=list)
    records: list = field(default_factory=list)
    fresh_reviews: dict = field(default_factory=dict)
    closed: set = field(default_factory=set)
    stopped: bool = False


STEPS = (
    step_rounds.read_tickets,
    step_rounds.read_rounds,
    step_rounds.plan_rounds,
    step_rounds.screen_parked_waits,
    step_rounds.prune_holds,
    step_rounds.collect_round_flags,
    step_rounds.decide_actions,
    step_rounds.hold_unprovable_starts,
    step_failures.screen_failures,
    step_failures.stop_when_paused,
    step_leases.maintain_parking,
    step_leases.run_wait_clock,
    step_leases.reconcile_board,
    step_leases.open_conflict_dispatches,
    step_leases.tend_leases,
    step_actions.filter_planned,
    step_actions.close_tickets,
    step_actions.dispatch_planned,
    step_actions.settle_verdicts,
    step_actions.sweep,
)


def run(check, steps=STEPS):
    for step in steps:
        step(check)
        if check.stopped:
            break
    return check.records + check.idle, check.flags
