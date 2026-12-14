from fleet.loop.decide import held_or_nonwork
from fleet.loop.run import landing
from fleet.store import StoreError, open_project

IDLE_PUSH = "push has not advanced"


def stale(rows, repository, tickets):
    return [(repo, issue) for repo, issue, _ in rows if repo == repository and (ticket := tickets.get(issue)) is not None
            and (not ticket.open or held_or_nonwork(ticket) or ticket.open_blockers)]


def queued(found, rows):
    holder = next(((repo, issue) for repo, issue, held in rows if held), None)
    return [flag for flag in found if not (holder and holder != (flag["repository"], flag["issue"])
                                           and flag["reason"].startswith(IDLE_PUSH))]


def flags(loop, project, pending, tickets):
    found = landing.flags(loop, project, pending)
    try:
        with open_project(project.database) as store:
            for key in stale(store.landing_slot(), project.repository, tickets):
                store.release_landing_slot(*key)
            rows = store.landing_slot()
    except StoreError as error:
        loop.log(f"fleet loop: {project.repository}: {error}")
        return found
    return queued(found, rows)
