from fleet.github.client import GitHubError
from fleet.github.landing import LandingGit, LandingPulls
from fleet.loop.run import landing
from fleet.store import open_project
from fleet.store.conflicts import BASE_CONFLICT as BASE_CONFLICT, CONFLICT_NOTES

PREVIEW_ATTEMPTS = 3


def conflicted(state):
    return state.state == "ci_failed" and state.blocked == BASE_CONFLICT


def conflict_notes(loop, project, state):
    pulls = LandingPulls(state.repository, state.branch, project.base_branch).listed()
    if not (pull := next((row for row in pulls if row["baseRefName"] == project.base_branch), None)):
        return None
    if pull["headRefOid"] != state.head_sha:
        raise GitHubError("the ticket pull request head does not match the round")
    git = LandingGit(loop.orcas[state.host], state.worktree, state.branch, project.base_branch)
    return preview(project, state, git)[1]


def preview(project, state, git):
    for _ in range(PREVIEW_ATTEMPTS):
        base = landing.base_head(project)
        git.fetch_base(base)
        if git.checked("rev-parse", "FETCH_HEAD") == base:
            break
    else:
        raise GitHubError("the base branch kept moving during the conflict preview")
    _, paths = git.merge_tree(state.head_sha, base)
    notes = "\n".join((f"{CONFLICT_NOTES}{base} into the task branch and resolve:", *paths)) if paths else None
    return base, notes


def retry_landing(loop, project, state, store, git, pulls, pull, sample):
    base, notes = preview(project, state, git)
    if not notes and (sample or base == state.landing_base or landing.gate_held(loop, state)):
        return False
    pulls.draft(pull)
    if notes:
        store.enter_landing(state, "landing_retry", base=base, notes=notes, clear_hold=True)
    else:
        store.settle_landing(state, "push")
    return True


def route_conflict(loop, project, state):
    if state.blocked or not (notes := conflict_notes(loop, project, state)):
        return None
    with open_project(project.database) as store:
        if store.settle_round_ci(state, "ci_failed", notes=notes, blocked=BASE_CONFLICT,
                                 failure=state.failure):
            return store.ticket_round(*state.key)


def conflict_round(state):
    return state.source == "ci" and (state.notes or "").startswith(CONFLICT_NOTES)


def receipt_account(allowed, observed, leased):
    if observed and observed == allowed:
        return leased
    return None


def holds_dispatch(record, dispatch):
    values = record.get("values") if isinstance(record, dict) else None
    return isinstance(values, dict) and values.get("FLEET_DISPATCH_ID") == dispatch


def brief_outstanding(record, dispatch):
    return isinstance(record, dict) and record.get("dispatch") == dispatch and record.get("sent") is not True
