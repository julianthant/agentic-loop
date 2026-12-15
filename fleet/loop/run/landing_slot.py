from fleet.loop.decide import held_or_nonwork
from fleet.store import StoreError, open_project


def stale(ticket):
    return not ticket.open or held_or_nonwork(ticket) or ticket.open_blockers


def stranded(store, repo, tickets, times, cutoff):
    for issue, taken in times.items():
        if taken is None or taken > cutoff:
            continue
        ticket = tickets.get(issue)
        state = store.ticket_round(repo, issue)
        if ticket and not stale(ticket) and state and not state.blocked:
            continue
        waiting = len(times) - 1
        noun = "ticket" if waiting == 1 else "tickets"
        return [{"repository": repo, "issue": issue, "tier": state.tier if state else ticket.tier if ticket else "normal",
                 "condition": "landing", "at": taken,
                 "reason": f"landing slot still held by inactive #{issue} with {waiting} {noun} waiting"}]
    return []


def snapshot(loop, project, tickets, cutoff):
    repo = project.repository
    times, alerts = {}, []
    try:
        with open_project(project.database) as store:
            times = store.landing_times(repo)
            releases = [issue for issue in times if (ticket := tickets.get(issue)) is not None and stale(ticket)]
            if releases:
                alerts = stranded(store, repo, tickets, times, cutoff)
                for issue in releases:
                    store.release_landing_slot(repo, issue)
                times = store.landing_times(repo)
            return times, stranded(store, repo, tickets, times, cutoff)
    except StoreError as error:
        loop.log(f"fleet loop: {repo}: {error}")
        return times, alerts
