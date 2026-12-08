from fleet.github.client import GitHubError
from fleet.github.landing import LandingGit, LandingPulls
from fleet.loop.run import landing
from fleet.store import open_project
from fleet.store.conflicts import BASE_CONFLICT as BASE_CONFLICT, CONFLICT_NOTES

PREVIEW_ATTEMPTS = 3


def conflict_notes(loop, project, state):
    pulls = LandingPulls(state.repository, state.branch, project.base_branch).listed()
    if not (pull := next((row for row in pulls if row["baseRefName"] == project.base_branch), None)):
        return None
    if pull["headRefOid"] != state.head_sha:
        raise GitHubError("the ticket pull request head does not match the round")
    git = LandingGit(loop.orcas[state.host], state.worktree, state.branch, project.base_branch)
    for _ in range(PREVIEW_ATTEMPTS):
        base = landing.base_head(project)
        git.fetch_base(base)
        if git.checked("rev-parse", "FETCH_HEAD") == base:
            break
    else:
        raise GitHubError("the base branch kept moving during the conflict preview")
    _, paths = git.merge_tree(state.head_sha, base)
    return "\n".join((f"{CONFLICT_NOTES}{base} into the task branch and resolve:", *paths)) if paths else None


def route_conflict(loop, project, state):
    if state.blocked or not (notes := conflict_notes(loop, project, state)):
        return None
    with open_project(project.database) as store:
        if store.settle_round_ci(state, "ci_failed", notes=notes, blocked=BASE_CONFLICT,
                                 failure=state.failure):
            return store.ticket_round(*state.key)


def conflict_round(state):
    return state.source == "ci" and (state.notes or "").startswith(CONFLICT_NOTES)


def receipt_account(allowed, observed):
    if not observed or observed != allowed:
        return None
    return observed


def goal_coder(receipt):
    if not isinstance(receipt, dict) or receipt.get("state") == "absent":
        return None
    outcome = receipt.get("outcome") if isinstance(receipt.get("outcome"), dict) else {}
    handle = outcome.get("handle") if outcome.get("kind") == "terminal" else None
    prompt = receipt.get("prompt") if isinstance(receipt.get("prompt"), dict) else {}
    if not handle or prompt.get("outcome") != "handed-to-terminal":
        return None
    return {"terminal": handle, "pane": outcome.get("paneKey"), "account": receipt.get("accountId"),
            "execution_host": outcome.get("executionHostId")}
