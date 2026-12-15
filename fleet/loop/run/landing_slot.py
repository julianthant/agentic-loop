from fleet.loop.decide import held_or_nonwork
from fleet.store import StoreError, open_project


def stale(ticket):
    return not ticket.open or held_or_nonwork(ticket) or ticket.open_blockers


def stranded(store, repo, tickets, times, released, cutoff):
    if not times:
        return []
    issue = next(iter(times))
    taken = times[issue]
    since = released if taken is None else taken
    if since is None or since > cutoff:
        return []
    ticket = tickets.get(issue)
    state = store.ticket_round(repo, issue)
    if taken is None:
        reason = f"landing slot unheld, #{issue} first in queue"
    elif ticket and not stale(ticket) and state and not state.blocked:
        return []
    else:
        reason = f"landing slot still held by inactive #{issue}"
    waiting = len(times) - 1
    noun = "ticket" if waiting == 1 else "tickets"
    return [{"repository": repo, "issue": issue, "tier": state.tier if state else ticket.tier if ticket else "normal",
             "condition": "landing", "at": since, "reason": f"{reason} with {waiting} {noun} waiting"}]


def snapshot(loop, project, tickets, cutoff):
    repo = project.repository
    times, alerts = {}, []
    try:
        with open_project(project.database) as store:
            times, released = store.landing_snapshot(repo)
            releases = [issue for issue in times if (ticket := tickets.get(issue)) is not None and stale(ticket)]
            if releases:
                alerts = stranded(store, repo, tickets, times, released, cutoff)
                for issue in releases:
                    store.release_landing_slot(repo, issue)
                times, released = store.landing_snapshot(repo)
            return times, stranded(store, repo, tickets, times, released, cutoff)
    except StoreError as error:
        loop.log(f"fleet loop: {repo}: {error}")
        return times, alerts
