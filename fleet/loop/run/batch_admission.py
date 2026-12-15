"""Member checks for the batch builder and merger. Neither pass advances serial landing."""

import re
from hashlib import sha256
from types import SimpleNamespace

from fleet.config.project import is_pathspec
from fleet.github.batch import contains_member
from fleet.github.checkout import GitTimeout, ensure_commit
from fleet.github.client import GitHubError
from fleet.github.landing import LandingGit, LandingPulls
from fleet.github.scope import path_problem
from fleet.github.tickets import owned_pathspecs, task_branch_problem
from fleet.loop.decide import HOLD_LABELS, approval
from fleet.loop.decide.batch_admission import eligible_ticket, matches_pull, ready, reviewed
from fleet.loop.escalation import TRUSTED, trusted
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
            if not (result := inspect(loop, project, store, base, state)):
                continue
            if problem := deferral(project, store, base, result[0]):
                loop.log(f"{repo}#{state.issue} skipped at {state.head_sha}: {problem}")
            else:
                members.append(result[0])
        except UNAVAILABLE:
            continue
    for pin in store.batch_pulls(repo):
        try:
            problem = operator_problem(loop, project, store, base, pin) or deferral(project, store, base, pin)
        except UNAVAILABLE:
            problem = "admission evidence unavailable"
        if problem:
            loop.log(f"{repo} operator PR #{pin['pull']} skipped at {pin['head']}: {problem}")
        else:
            members.append(pin)
    distinct = {}
    for member in sorted(members, key=lambda member: member["ready_at"]):
        if distinct.setdefault(member["head"], member) is not member:
            loop.log(f"{repo} PR #{member['pull']} skipped: PR #{distinct[member['head']]['pull']} has the same head")
    return list(distinct.values())


def deferral(project, store, base, member):
    for conflict in store.batch_conflicts(project.repository, member):
        for earlier in conflict["earlier"]:
            if not landed(project, base, earlier):
                name = f"operator PR #{earlier['pull']}" if earlier["issue"] is None else f"#{earlier['issue']}"
                return f"waits for {name} at {earlier['head']} to land"


def landed(project, base, earlier):
    return (ensure_commit(project.root, base) and ensure_commit(project.root, earlier["head"])
            and contains_member(project.root, earlier["head"], base))


def member_problem(loop, project, store, base, member):
    if member["issue"] is None:
        return operator_problem(loop, project, store, base, member)
    state = store.ticket_round(project.repository, member["issue"])
    result = state and ready([state]) and inspect(loop, project, store, base, state)
    if not result or result[0] != member:
        return "it no longer matches its reservation or lacks evidence"


def review_ok(store, state, info, git, base, config):
    head = state.head_sha
    verdict = store.canonical_verdict(*state.key, head)
    if not verdict and info.kind != "ui":
        if legacy_verdicts(trusted(info.comments), head):
            return False
        head = state.reviewed_sha
        if (not COMMIT.fullmatch(head or "") or state.landing_base != base or head == state.head_sha
                or not git.equivalent(head, base, state.head_sha, config.get("landing_allow_paths", []),
                                      pathless=store.batch_returned(state))):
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


def task_proof(loop, project, state, config, pulls, pull):
    repo = project.repository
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
    return sample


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
    if not task_proof(loop, project, state, config, pulls, pull):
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
    tickets = [m["issue"] for m in members if m["issue"] is not None]
    if operation is not None and (not assembling or operation not in [{"disarm": issue} for issue in tickets]):
        return

    def hold(reason):
        store.update_batch(batch, blockers=[reason])

    repo, base = project.repository, batch["base"]
    if fresh_head(repo, project.base_branch) != base:
        return hold("Base moved or unavailable. Rebuild before landing.")
    states = store.ticket_rounds(repo)
    selected = ready(states[issue] for issue in tickets if issue in states)
    if [s.issue for s in selected] != tickets:
        return hold("Reserved rounds changed or are no longer ready.")
    try:
        for member in members:
            if member["issue"] is None:
                label = f"operator PR #{member['pull']}"
                if problem := operator_problem(loop, project, store, base, member):
                    return hold(f"{label}: {problem}")
                continue
            state = states[member["issue"]]
            label = f"#{state.issue}"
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
        return hold(f"{label} admission evidence unavailable.")
    if fresh_head(repo, project.base_branch) != base:
        return hold("Base moved or unavailable. Rebuild before landing.")
    return store.guard_batch(batch, selected, stage="admitted" if assembling else "merge_ready", blockers=[])


CLOSING = re.compile(r"\b(?:clos(?:e[sd]?|ing)|fix(?:e[sd]|ing)?|resolv(?:e[sd]?|ing))\b[:\s]+"
                     r"(?:[\w.-]+/[\w.-]+)?#\d+|\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\b[:\s]+https?://", re.I)


def operator_evidence(loop, project, store, base, request):
    repo, branch, head = request["repository"], request["branch"], request["head"]
    config = metadata.configuration(project)
    prefix = config.get("landing_batch_prefix")
    if (repo != project.repository or config.get("repository") != repo or not prefix or not request["scope"]
            or config["base_branch"] != project.base_branch or branch.startswith(prefix)
            or task_branch_problem(branch) or branch == project.base_branch or not COMMIT.fullmatch(head)
            or not COMMIT.fullmatch(base or "") or not all(map(is_pathspec, request["scope"]))
            or not store.unowned_pull(request)):
        return
    for row in loop.tracking.issues(repo):
        ticket, info = read_ticket(row)
        if ticket.open and (info.branch == branch or ticket.head == head
                            or (row.get("pull_request") or {}).get("number") == request["pull"]
                            or any(ref["number"] == request["pull"] for ref in row.get("pull_requests", []))):
            return
    state = SimpleNamespace(branch=branch, head_sha=head, failure=None)
    pulls = LandingPulls(repo, branch, project.base_branch)
    pull = pulls.operator_pull()
    if (not matches_pull(state, pull) or pull["number"] != request["pull"] or pull["isDraft"] is not False
            or pull["authorAssociation"] not in TRUSTED or pull["mergeable"] != "MERGEABLE"
            or pull["mergeStateStatus"] == "DIRTY" or pull["reviewDecision"] not in (None, "APPROVED")
            or pull["closingIssuesReferences"]["totalCount"] != 0 or not pull["title"].strip()
            or not isinstance(pull["body"], str) or fresh_head(repo, branch) != head):
        return
    labels = pull["labels"]
    if labels["pageInfo"]["hasNextPage"] is not False or any(r["name"] in HOLD_LABELS for r in labels["nodes"]):
        return
    reviews = pull["latestOpinionatedReviews"]
    approved = [r["id"] for r in reviews["nodes"] if r["state"] == "APPROVED" and r["authorAssociation"] in TRUSTED
                and r["commit"]["oid"] == head and r["id"]]
    if (reviews["pageInfo"]["hasNextPage"] is not False or not approved
            or any(r["state"] == "CHANGES_REQUESTED" for r in reviews["nodes"])):
        return
    sample = task_proof(loop, project, state, config, pulls, pull)
    if (not sample or any(type(sample[key]) is not int or sample[key] <= 0 for key in ("id", "run_attempt"))
            or not ensure_commit(project.root, base) or not ensure_commit(project.root, head)):
        return
    git = LandingGit(None, project.root, branch, project.base_branch)
    text = pull["title"] + "\0" + pull["body"]
    if (CLOSING.search(text) or CLOSING.search(git.checked("log", "--format=%B", f"{base}..{head}"))
            or not scope_ok(git, base, head, request["scope"], config, pull["body"])
            or git.checked("diff", "--name-only", "-z", "--no-renames", f"{base}...{head}", "--", ".",
                           *(f":(exclude,glob){spec}" for spec in request["scope"]))
            or not git.approved(git.checked("merge-base", base, head), head, config.get("operator_approval_paths", []), [])
            or pulls.operator_pull() != pull or fresh_head(repo, project.base_branch) != base):
        return
    pin = dict(request, issue=None, kind="operator", node=pull["id"], base_branch=project.base_branch,
               metadata=sha256(text.encode()).hexdigest(), reviews=sorted(approved), workflow=config["task_ci_workflow"],
               run=sample["id"], attempt=sample["run_attempt"])
    return pin, pulls, pull["autoMergeRequest"]


def operator_problem(loop, project, store, base, member):
    request = {key: member[key] for key in ("repository", "pull", "branch", "head", "scope")}
    result = operator_evidence(loop, project, store, base, request)
    if not result:
        return "head changed, conflicts or lacks admission evidence"
    if result[2] is not None:
        return "auto-merge is enabled"
    current = dict(result[0], ready_at=member["ready_at"])
    if current != member:
        changed = sorted(key for key in current.keys() | member.keys() if current.get(key) != member.get(key))
        return f"changed {', '.join(changed)}. Refresh with fleet batch add-pr"


def add_pull(loop, project, store, repo, pull, branch, head, scope):
    request = dict(repository=repo, pull=pull, branch=branch, head=head, scope=scope)
    if repo != project.repository or store.landing_batch():
        raise ValueError("wrong repository or batch already cut")
    try:
        base = fresh_head(repo, project.base_branch)
        result = operator_evidence(loop, project, store, base, request)
        if result:
            pin, pulls, auto = result
            if auto is not None and store.adopt_pull(pin, disarm=True):
                pulls.cli("merge", pull, "--disable-auto")
                result = operator_evidence(loop, project, store, base, request)
            if result and result[0] == pin and result[2] is None and store.adopt_pull(pin, disarm=False):
                return pin
    except UNAVAILABLE as error:
        raise ValueError(f"operator PR #{pull} admission evidence unavailable") from error
    raise ValueError(f"operator PR #{pull} is ineligible, changed or auto-merge is not confirmed off")


def operator_failure(store, batch, head, reason):
    """Hold a builder conflict or isolated check failure for the operator who supplied this head."""
    for member in batch["members"]:
        if member["issue"] is None and member["head"] == head:
            blocker = f"operator PR #{member['pull']} at {head}: {reason}"
            failed = batch["receipts"].get("operator_failures", {})
            receipts = batch["receipts"] | {"operator_failures": failed | {str(member["pull"]): head}}
            return store.update_batch(batch, stage="operator", blockers=[blocker], receipts=receipts)
