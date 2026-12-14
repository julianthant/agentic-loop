from functools import partial

from fleet.loop.decide import held_or_nonwork
from fleet.loop.issue import decision_issue
from fleet.loop.run._dependency_wait import blockers, other_blockers, ref_names
from fleet.loop.run.inputs import TrackingError

RESUME = "resume_blocked"
RESUME_HOLD = "dependency-resume"


def blocker_states(loop, repository, states, snapshots):
    refs = set().union(*(blockers(state) for state in states.values()))
    evidence = {ref: snapshots[ref] for ref in refs & snapshots.keys()}
    samples = loop._blocker_samples.get(repository, {})
    if missing := refs - evidence.keys():
        evidence.update({ref: samples[ref] for ref in missing & samples.keys()})
        loop.jobs.submit(("round blockers", repository), partial(sample_blockers, loop, repository, missing))
    else:
        loop._blocker_samples.pop(repository, None)
    return evidence


def sample_blockers(loop, repository, refs):
    samples = {}
    for ref in sorted(refs):
        try:
            samples[ref] = fresh_blocker_state(loop, ref)
        except TrackingError:
            samples[ref] = None
    loop._blocker_samples[repository] = samples


def fresh_blocker_state(loop, ref):
    repo, number = ref
    registered = next((project.repository for project in loop.projects if project.repository.casefold() == repo), repo)
    return decision_issue(loop.tracking, registered, number).get("state")


def resume_hold(reason):
    return f"dependency resume held: {reason}"


def hold_resume(loop, state, reason):
    loop.resume_holds[state.key] = state, {"repository": state.repository, "issue": state.issue, "tier": state.tier,
                                           "condition": RESUME_HOLD, "at": state.updated_at, "reason": resume_hold(reason),
                                           "wait": state.blocked}
    return f"waiting: {reason}"


def resume_flags(loop, repository, states, planned):
    resuming = {action.issue for action in planned if action.kind == RESUME}
    for key, (state, flag) in list(loop.resume_holds.items()):
        if key[0] == repository and (states.get(key[1]) != state or key[1] not in resuming):
            loop.resume_holds.pop(key, None)
    return [flag for key, (_, flag) in list(loop.resume_holds.items()) if key[0] == repository]


def ticket_refusal(ticket, info, state, evidence):
    if not ticket.open:
        return "the ticket is closed"
    if held_or_nonwork(ticket):
        return "the ticket is held or is not a work item"
    if others := other_blockers(state, ticket, evidence or {}):
        return f"the ticket is still blocked by {ref_names(state.repository, others)}"
    if info.branch != state.branch:
        return f"the ticket names branch {info.branch} but the round is on {state.branch}"
    if evidence is None:
        return None
    if not evidence:
        return "the round names no dependency"
    if pending := [f"{repo}#{number} is {found or 'unknown'}" for (repo, number), found in evidence.items() if found != "closed"]:
        return "fresh tracking does not show every dependency closed: " + ", ".join(pending)
    return None
