from hashlib import sha256
from pathlib import Path

from fleet.store.conflicts import CONFLICT_NOTES


def branch_name(prefix, batch):
    return f"{prefix}{batch['generation']}-{sha256(batch['request'].encode()).hexdigest()[:12]}"


def drifted(batch, base_branch, config):
    branches = {base_branch, config.get("base_branch"), *(member["base_branch"] for member in batch["members"])}
    return len(branches) != 1 or batch["workflow"] != config.get("landing_batch_workflow")


def label(member):
    return f"operator PR #{member['pull']}" if member["issue"] is None else f"#{member['issue']}"


def describe(batch):
    members = batch["members"]
    title = f"Landing batch {batch['generation']}: " + ", ".join(map(label, members))
    lines = [f"{place}. {label(member)}" + ("" if member["issue"] is None else f" from #{member['pull']}")
             + f" at `{member['head']}`" for place, member in enumerate(members, 1)]
    return title, "\n".join((f"Fleet built this branch on `{batch['base']}` from these heads, in order.", "", *lines))


def conflict_reason(member, conflict):
    against = "the base" if conflict.against == "base" else "an earlier member"
    return f"{label(member)} conflicts with {against}: " + (", ".join(conflict.paths) or "no paths reported")


def split_conflicts(batch, conflicts):
    members = {member["head"]: member for member in batch["members"]}
    outcomes = {"coder": [], "operator": [], "deferred": []}
    for conflict in conflicts:
        member = members[conflict.head]
        outcome = "deferred" if conflict.against == "member" else "operator" if member["issue"] is None else "coder"
        outcomes[outcome].append((member, conflict))
    return outcomes


def conflict_evidence(batch, member, conflict):
    shared = dict(conflict.earlier)
    earlier = [dict({key: row[key] for key in ("issue", "pull", "branch", "head")}, paths=list(shared[row["head"]]))
               for row in batch["members"] if row["head"] in shared]
    return dict(issue=member["issue"], pull=member["pull"], head=conflict.head, base=batch["base"],
                against=conflict.against, paths=list(conflict.paths), earlier=earlier)


def coder_notes(batch, conflict):
    paths = conflict.paths or ("Git reported a conflict without naming paths.",)
    return "\n".join((f"{CONFLICT_NOTES}{batch['base']} into task head {conflict.head} and resolve:", *paths))


def identity(pull):
    return {"number": pull["number"], "node": pull["id"]}


def pull_problem(pulls, batch, base_branch):
    if len(pulls) != 1:
        return "More than one pull request uses the batch branch."
    [pull] = pulls
    expected = dict(state="OPEN", headRefName=batch["branch"], headRefOid=batch["built_head"], baseRefName=base_branch)
    if any(pull.get(key) != value for key, value in expected.items()):
        return "The batch pull request is closed, or its head or base moved."
    if pull.get("autoMergeRequest", True) is not None:
        return "The batch pull request auto-merge is not confirmed off."
    if batch["pull"] and batch["pull"] != identity(pull):
        return "The batch branch has a different pull request than the recorded one."
    return None


def select_run(runs, batch, base_branch, *, workflow=None, event="pull_request"):
    return max(matching_runs(runs, batch, base_branch, workflow=workflow, event=event), key=order, default=None)


def matching_runs(runs, batch, base_branch, *, workflow=None, event="pull_request"):
    workflow = workflow or batch["workflow"]

    def repository(run, key):
        return ((run.get(key) or {}).get("full_name") or "").casefold() == batch["repository"].casefold()

    def intended(run):
        return (run.get("head_sha") == batch["built_head"] and run.get("head_branch") == batch["branch"]
                and run.get("event") == event and Path(run.get("path") or "").name == workflow
                and all(type(run.get(key)) is int for key in ("id", "run_number", "run_attempt"))
                and repository(run, "repository") and repository(run, "head_repository")
                and (event == "workflow_dispatch" or any(pull.get("number") == batch["pull"]["number"]
                        and (pull.get("base") or {}).get("ref") == base_branch for pull in run.get("pull_requests") or [])))

    return [dict(id=run["id"], number=run["run_number"], attempt=run["run_attempt"], workflow=workflow,
                 event=run["event"], head=run["head_sha"], status=run.get("status"), conclusion=run.get("conclusion"))
            for run in runs if intended(run)]


def order(run):
    return run["number"], run["attempt"]


def proofs_pass(batch, base_branch, runs, contexts, rows, extras):
    def green(sample):
        return sample and sample["status"] == "completed" and sample["conclusion"] == "success"

    sample = select_run(runs.values(), batch, base_branch)
    if not green(sample) or sample != batch["run"] or not contexts.issubset(row["name"] for row in rows):
        return False
    for row in rows:
        run = runs.get(row["id"])
        if row["bucket"] != "pass" or not run:
            return False
        latest = select_run(runs.values(), batch, base_branch, workflow=Path(run["path"]).name)
        if not green(latest) or latest["id"] != row["id"]:
            return False
    if not isinstance(extras, list) or set(extras) != set(batch["checks"]):
        return False
    for workflow, pin in batch["checks"].items():
        if (not workflow or pin.get("ref") != batch["branch"] or not isinstance(pin.get("key"), str) or not pin["key"]
                or any(type(pin[key]) is not int or pin[key] <= 0 for key in ("id", "attempt"))):
            return False
        extra = select_run(runs.values(), batch, base_branch, workflow=workflow, event="workflow_dispatch")
        if not green(extra) or (extra["id"], extra["attempt"]) != (pin["id"], pin["attempt"]):
            return False
    return True
