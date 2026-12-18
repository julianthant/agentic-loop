from fleet.store import Decision
from fleet.store.run_breaker import active_trips, mark_escalated, mark_woken, pending_escalations, pending_wakes

BREAKER_KIND = "full suite breaker"


def _ident(repository, trip):
    return f"{repository}:full-suite:breaker:{trip}"


def publish_trips(decisions, repository, database, now):
    trips, active = pending_wakes(database), active_trips(database)
    listed = {_ident(repository, trip) for trip in active}
    for row in decisions.list_decisions():
        if row.kind == BREAKER_KIND and row.sender == repository and row.message_id not in listed:
            decisions.resolve(row.message_id)
    if trips and (latest := trips[-1])["id"] in active:
        older = len(trips) - 1
        backlog = f" Covers {older} older trip{'s' if older != 1 else ''}." if older else ""
        decisions.add(Decision(
            _ident(repository, latest["id"]), BREAKER_KIND, repository,
            f"Full-suite circuit breaker: {latest['reason']}",
            f"Run {latest['id']} at {latest['sha']}.{backlog}", now))
    if trips:
        mark_woken(database, trips)
    if alerts := pending_escalations(database):
        mark_escalated(database, alerts)
