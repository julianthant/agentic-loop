from functools import partial

from fleet.config.machine import DEFAULT_WAIT_MINUTES
from fleet.loop.decide import Action
from fleet.loop.decide.wait_clock import PERSON_ONLY
from fleet.loop.run._dependency_wait import PERSON_STEP, PROSE_REF
from fleet.loop.run.dependency_resume import RESUME
from fleet.store import open_project
from fleet.store.errors import StoreError
from fleet.store.parked_waits import clear_wait, cleared_waits

HEAD = "Fleet wait clock:"
CONDITION = "ci-round"


def clock_text(minutes):
    span = f"{minutes} minute" if minutes == 1 else f"{minutes} minutes"
    return (f"{HEAD} No answer arrived in {span}. Proceed on your own recommendation and record the decision and "
            "its reason in progress.md. A step that an earlier ruling reserved for the operator is yours to do "
            "unless it is a sign-in, a live run on real data, a production release or an operator preview. If the "
            "ticket cannot be done as written, end it with a clean report.")


def operator_wait(state):
    if state is None or state.state != "coding" or not state.blocked:
        return False
    text = state.blocked.replace("`", " ").strip()
    return bool(PERSON_STEP.match(text)) and not PERSON_ONLY.search(text) and not PROSE_REF.search(text)


def clocked(state):
    return operator_wait(state) and (state.notes or "").startswith(HEAD)


def verdict(state, leased, cleared, now, minutes):
    if not minutes or leased or not operator_wait(state):
        return None
    if clocked(state):
        return "resume"
    if cleared and cleared["dispatch"] != state.dispatch and state.resume_rounds > 0:
        return "repeat"
    return "clear" if now - state.updated_at >= minutes * 60 else None


def request_key(state):
    return f"fleet:{state.repository}#{state.issue}:wait-clock:{state.dispatch}:{state.updated_at}"


def repeated(flag, cleared):
    return flag | {"reason": f"{flag['reason']} (the wait clock already restarted this ticket after: {cleared['wait']})"}


def screen(loop, project, states, leases, now, pending, planned, flags):
    minutes = loop.machine.get("wait_minutes", DEFAULT_WAIT_MINUTES)
    if not minutes or loop.paused or not any(
            flag["condition"] == CONDITION and operator_wait(states.get(flag["issue"])) for flag in flags):
        return pending, planned, flags
    try:
        with open_project(project.database) as store:
            cleared = cleared_waits(store, project.repository)
    except StoreError as error:
        loop.log(f"fleet loop: {project.repository}: parked wait clock: {error}")
        return pending, planned, flags
    leased, kept, resumed = {lease.issue for lease in leases}, [], []
    for flag in flags:
        issue, state = flag["issue"], states.get(flag["issue"])
        step = verdict(state, issue in leased, cleared.get(issue), now, minutes) if flag["condition"] == CONDITION else None
        if step == "resume":
            resumed.append(Action(RESUME, issue, "coder", 0, state.tier))
            continue
        if step == "clear":
            loop.jobs.submit((project.repository, "parked wait", issue),
                             partial(clear, loop, project, state, minutes), log=loop.log)
        kept.append(repeated(flag, cleared[issue]) if step == "repeat" else flag)
    return pending, planned + resumed, kept


def clear(loop, project, state, minutes):
    notes = clock_text(minutes) + (f"\n\n{state.notes}" if state.notes else "")
    with open_project(project.database) as store:
        if clear_wait(store, state, request=request_key(state), notes=notes):
            loop.log(f"fleet loop: {state.repository}#{state.issue}: {state.blocked}: cleared after "
                     f"{minutes} minutes; one coder round resumes on its own recommendation")
