"""Member checks for the batch builder and merger. Neither pass advances serial landing."""

from hashlib import sha256

from fleet.github.checkout import GitTimeout
from fleet.github.client import GitHubError
from fleet.github.landing import LandingGit, LandingPulls
from fleet.github.scope import path_problem
from fleet.github.tickets import owned_pathspecs
from fleet.loop.decide import approval
from fleet.loop.decide.batch_admission import eligible_ticket, matches_pull, ready, reviewed
from fleet.loop.escalation import trusted
from fleet.loop.run import landing, landing_tracking, metadata, rounds
from fleet.loop.run.gates import gate_pending
from fleet.loop.run.inputs import TrackingError, read_ticket
from fleet.loop.run.settlement import fresh_head
from fleet.orca import OrcaError
from fleet.store.authors import COMMIT
from fleet.store.tickets import agrees
from fleet.store.verdicts import legacy_verdicts

UNAVAILABLE = (GitHubError, GitTimeout, TrackingError, OrcaError, OSError, ValueError, KeyError, TypeError, AttributeError)


def candidates(loop, project, store, base):
    repo = project.repository
    if not COMMIT.fullmatch(base or "") or fresh_head(repo, project.base_branch) != base:
        return []
    members = []
    for state in ready(store.ticket_rounds(repo).values()):
        try:
            if result := inspect(loop, project, store, base, state):
                members.append(result[0])
        except UNAVAILABLE:
            continue
    return members


def review_ok(store, state, info, git, base, config):
    head = state.head_sha
    verdict = store.canonical_verdict(*state.key, head)
    if not verdict and info.kind != "ui":
        if legacy_verdicts(trusted(info.comments), head):
            return False
        head = state.reviewed_sha
        if (not COMMIT.fullmatch(head or "") or state.landing_base != base or head == state.head_sha
                or not git.equivalent(head, base, state.head_sha, config.get("landing_allow_paths", []))):
            return False
        verdict = store.canonical_verdict(*state.key, head)
    legacy = legacy_verdicts(trusted(info.comments), head)
    return reviewed(verdict, info.kind, head) and (not legacy or verdict and agrees(verdict, legacy))


def scope_ok(git, base, head, owned, config, body):
    def changes(specs):
        output = git.checked("diff", "--name-only", "--no-renames", "-z", f"{base}...{head}", "--", *specs)
        if output and not output.endswith("\0"):
            raise GitHubError("incomplete landing path list")
        return output.split("\0")[:-1]

    return owned is not None and changes([]) and not path_problem(owned, config.get("tickets", {}), body, changes)


def inspect(loop, project, store, base, state):
    repo, issue = state.key
    if not store.match_unleased_round(state):
        return
    row = landing_tracking.fresh_issue(loop.tracking, repo, issue)
    ticket, info = read_ticket(row, loop.machine["tiers"])
    if not eligible_ticket(state, row, ticket, info) or gate_pending(info.gate, info.comments, state.head_sha):
        return
    pulls = LandingPulls(repo, state.branch, project.base_branch)
    pull = pulls.find()
    if (not matches_pull(state, pull) or not store.owns_member(state, pull["number"])
            or fresh_head(repo, state.branch) != state.head_sha):
        return
    title, body = landing.landing_metadata(loop, project, state, None)
    if (pull.get("title"), pull.get("body")) != (title, body):
        return
    config = metadata.configuration(project)
    if config.get("repository") != repo or config.get("base_branch") != project.base_branch:
        return
    workflow = loop.tracking.task_workflow(repo)
    runs = loop.tracking.commit_runs(repo, state.head_sha).values()
    sample = rounds.latest_run(runs, state, workflow)
    if (not sample or workflow != config.get("task_ci_workflow") or sample.get("status") != "completed"
            or sample.get("event") not in ("push", "pull_request") or not sample.get("id")
            or not sample.get("run_attempt") or sample.get("conclusion") != "success" or rounds.stale_run(state, sample)):
        return
    if sample["event"] == "pull_request" and not any(
            pr.get("number") == pull["number"] and pr["base"]["ref"] == project.base_branch
            for pr in sample.get("pull_requests", [])):
        return
    if pulls.requires_check(rounds.METADATA_CHECK, pull):
        _, checks = pulls.required_checks(pull)
        rows = [check for check in checks if check["name"] == rounds.METADATA_CHECK]
        passed = {run["id"] for run in runs if run.get("head_sha") == state.head_sha and run.get("status") == "completed"}
        if (not rows or metadata.pending(state.head_sha, runs, rows)
                or any(check["bucket"] != "pass" or metadata.run_id(check) not in passed for check in rows)):
            return
    git = LandingGit(loop.orcas[state.host], state.worktree, state.branch, project.base_branch)
    git.fetch_base(base)
    if (not scope_ok(git, base, state.head_sha, owned_pathspecs(row["body"]), config, body)
            or not review_ok(store, state, info, git, base, config)
            or not git.approved(git.checked("merge-base", base, state.head_sha), state.head_sha,
                                config.get("operator_approval_paths", []), approval.approvals(info.comments))):
        return
    pin = dict(issue=issue, head=state.head_sha, branch=state.branch, pull=pull["number"], node=pull["id"],
               base_branch=project.base_branch, kind=info.kind, gate=info.gate, ready_at=state.updated_at,
               metadata=sha256(f"{title}\0{body}".encode()).hexdigest())
    current = pulls.find()
    if current and all(current[key] == pull[key] for key in (
            "number", "id", "state", "headRefName", "headRefOid", "baseRefName", "title", "body", "autoMergeRequest")):
        return pin, pulls, current


def admit(loop, project, store, batch):
    """Return the next revision only when the entire reservation is safe for this pass."""
    if not batch or batch != store.landing_batch() or batch["repository"] != project.repository:
        return
    assembling = batch["stage"] == "reserved"
    if not assembling and (batch["stage"] != "tested" or not batch["built_head"]):
        return
    members = batch["members"]
    operation = batch["operation"]
    if operation is not None and (not assembling or operation not in [{"disarm": m["issue"]} for m in members]):
        return

    def hold(reason):
        store.update_batch(batch, blockers=[reason])

    repo, base = project.repository, batch["base"]
    if fresh_head(repo, project.base_branch) != base:
        return hold("Base moved or unavailable. Rebuild before landing.")
    states = store.ticket_rounds(repo)
    selected = ready(states[m["issue"]] for m in members if m["issue"] in states)
    if [s.issue for s in selected] != [m["issue"] for m in members]:
        return hold("Reserved rounds changed or are no longer ready.")
    try:
        for state, member in zip(selected, members):
            result = inspect(loop, project, store, base, state)
            if not result or result[0] != member:
                return hold(f"#{state.issue} no longer matches its reservation or lacks evidence.")
            _, pulls, pull = result
            if pull["autoMergeRequest"] is not None:
                if not assembling or operation is not None:
                    return hold(f"#{state.issue} auto-merge is not confirmed off.")
                batch = store.guard_batch(batch, selected, operation={"disarm": state.issue})
                if not batch:
                    return
                pulls.cli("merge", member["pull"], "--disable-auto")
                result = inspect(loop, project, store, base, state)
                if not result or result[0] != member or result[2]["autoMergeRequest"] is not None:
                    return hold(f"#{state.issue} auto-merge is not confirmed off.")
            if batch["operation"] == {"disarm": state.issue}:
                batch = store.guard_batch(batch, selected, operation=None)
                if not batch:
                    return
                operation = None
    except UNAVAILABLE:
        return hold(f"#{state.issue} admission evidence unavailable.")
    if fresh_head(repo, project.base_branch) != base:
        return hold("Base moved or unavailable. Rebuild before landing.")
    return store.guard_batch(batch, selected, stage="admitted" if assembling else "merge_ready", blockers=[])
