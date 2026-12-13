from fleet.loop.decide import held_or_nonwork
from fleet.loop.escalation import trusted
from fleet.loop.run import actions
from fleet.loop.run.custody import LAUNCH_HOLD_SECONDS, gone, saved_intent
from fleet.store import open_project, seats
from fleet.store.authors import write_head_author
from fleet.store.verdicts import legacy_verdicts


def bind_unleased(store, state, session, request, fallback, legacy):
    managed = session.route.startswith(actions.MANAGED_LEASE_ROUTES)
    if state.state != "reviewing":
        return store.open_review_lease(state, session, request, fallback=fallback, legacy=legacy, managed=managed)
    with store.question_admission():
        if (not store.match_unleased_round(state) or store.verdict_blocks_review(state, legacy)
                or not store.bind_attempt(state.issue, request, state.head_sha, session.dispatch)):
            return False
        if state.coder_route:
            write_head_author(store, state.issue, state.head_sha, state.coder_route)
        store.open_lease(state.issue, "reviewer", repository=state.repository, stage="Reviewing", session=session,
                         commit=state.head_sha, managed=managed, same_model_fallback=fallback,
                         log=("reviewer_started", state.head_sha[:7]))
        return True


def update_review_hold(loop, project, issue):
    hold = (project.repository, issue, "reviewer")
    with open_project(project.database) as store:
        attempt = store.review_attempt(issue)
    if attempt and attempt.phase == "starting" and attempt.expected and not attempt.dispatch:
        saved = saved_intent(loop.accounts, attempt.request)
        if saved and loop.clock() - saved["checked_at"] >= LAUNCH_HOLD_SECONDS:
            loop.launch_holds[hold] = {
                "repository": project.repository, "issue": issue, "tier": saved["tier"],
                "condition": "review-start", "at": saved["checked_at"] + LAUNCH_HOLD_SECONDS,
                "reason": f"reviewer replacement is unresolved for request {attempt.request}"}
            return
    loop.launch_holds.pop(hold, None)


def incumbent_gone(loop, host, dispatch, terminal):
    known = loop.accounts.reservations(seats.stop_evidence, dispatch, host, terminal)
    terminal = terminal or known.get("terminal")
    return terminal and (loop.accounts.reservations(seats.verified_exit, dispatch, host, terminal)
                         or gone(loop.orcas[host], dispatch, known | {"terminal": terminal}))


def has_verdict(store, state, fresh):
    return bool(store.canonical_verdict(*state.key, state.head_sha)
                or legacy_verdicts(trusted(fresh.get("comments") or []), state.head_sha))


def skipped_review(state, ticket, leased):
    if state.blocked:
        return state.blocked
    if state.issue in leased:
        return "ticket still leased"
    if not ticket or not ticket.open:
        return "ticket unavailable or closed"
    if held_or_nonwork(ticket):
        return "ticket held or not a work item"
    if ticket.open_blockers:
        return "blocked by " + ", ".join(f"#{number}" for number in ticket.open_blockers)
    if not state.coder_route:
        return "no recorded author for the reviewed head"
    return "ticket changing seats or closing"
