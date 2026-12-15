from fleet.loop.decide import held_or_nonwork
from fleet.store import StoreError, open_project


def stale(ticket):
    return not ticket.open or held_or_nonwork(ticket) or ticket.open_blockers


def snapshot(loop, project, tickets):
    repo = project.repository
    times = {}
    try:
        with open_project(project.database) as store:
            times = store.landing_times(repo)
            for issue in times:
                if (ticket := tickets.get(issue)) is not None and stale(ticket):
                    store.release_landing_slot(repo, issue)
            times = store.landing_times(repo)
    except StoreError as error:
        loop.log(f"fleet loop: {repo}: {error}")
    return times
