from fleet.accounts import worker_limits
from fleet.accounts.pick import SeatPick, pick_seat
from fleet.loop.run import tells
from fleet.loop.run.seating import seatable
from fleet.loop.run.switch import switch_seats
from fleet.store import open_project
from fleet.store.authors import reviewer_exclusions


def move(loop, project, lease, info, reason, seats, accounts, now):
    record = {"repository": project.repository, "issue": lease.issue, "role": lease.role, "kind": "move",
              "attempt": lease.restarts, "tier": lease.session.tier, "account": lease.session.account}
    host = lease.session.host
    if host in loop._down() or host not in loop.orcas:
        return {**record, "state": "skipped: host down"}
    if loop._held(lease):
        return {**record, "state": "waiting: open question"}
    if reason == worker_limits.PROJECT:
        tells.request_handoff(loop, project, lease, reason)
        return {**record, "state": "waiting: project handoff"}
    others = [seat for seat in switch_seats(loop, seats)
              if (seat.repository, seat.issue, seat.role) != (lease.repository, lease.issue, lease.role)]
    coder = next((seat for seat in others
                  if (seat.repository, seat.issue, seat.role) == (lease.repository, lease.issue, "coder")), None)
    excluded = coder.latest_coder_models if coder else None
    if lease.role == "reviewer":
        with open_project(project.database) as store:
            excluded = reviewer_exclusions(store, lease.issue, lease.commit, coder)
    if lease.role == "reviewer" and excluded is None:
        pick = SeatPick(wait_reasons=("no recorded author for the reviewed head",))
    else:
        free_accounts = [a for a in seatable(accounts, loop.machine) if a.key.host == host
                         and (reason != worker_limits.HANDOFF or a.key.account != lease.session.account)]
        pick = pick_seat(lease.session.tier, info.kind, lease.role, loop.machine["tiers"], free_accounts, others,
                         now=now, limits=loop.machine["limits"], author_models=excluded or () if lease.role == "reviewer" else (),
                         excluded_models=excluded or () if lease.role != "reviewer" else (), split=loop.machine.get("split"))
    free = pick.route is not None
    state = f"moving: {reason}" if free else f"resting: {reason}; " + "; ".join(pick.wait_reasons)
    tells.request_handoff(loop, project, lease, reason, free=free)
    return {**record, "state": state}
