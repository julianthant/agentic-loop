from functools import partial
from uuid import uuid4

from fleet.github.batch import batch_tree, build_batch, publish_batch, remote_batch_head
from fleet.github.checkout import ensure_commit
from fleet.github.landing import LandingPulls
from fleet.loop.decide.batch_admission import ready
from fleet.loop.decide.batch_proofs import next_proof
from fleet.loop.decide.batch_run import (branch_name, coder_notes, conflict_evidence, conflict_reason, describe, drifted,
                                         identity, label, order, proofs_pass, pull_problem, select_run, split_conflicts)
from fleet.loop.run import batch_proofs, batch_settle, metadata
from fleet.loop.run.batch_admission import UNAVAILABLE, admit, candidates, operator_failure
from fleet.loop.run.settlement import fresh_head
from fleet.store import open_project
from fleet.store.authors import COMMIT


def advance(loop, project):
    """Take one persisted step. Call it off the loop thread."""
    config = metadata.configuration(project)
    if not config.get("landing_batch_prefix"):
        return
    with open_project(project.database) as store:
        batch = store.landing_batch()
        if not batch:
            cut(loop, project, store, config)
        elif batch["repository"] == project.repository:
            try:
                if drifted(batch, project.base_branch, config):
                    return block(store, batch, "The configured base branch or batch workflow changed after the cut.")
                if batch["stage"] == "merging":
                    return batch_settle.confirm(project, store, batch)
                if batch["stage"] in ("checking", "tested", "merge_ready") and "tree" in batch["receipts"]:
                    if batch_settle.confirm(project, store, batch):
                        return
                if (batch["stage"] in ("checking", "tested", "merge_ready")
                        or batch["stage"] in ("reserved", "admitted", "built", "published") and batch["blockers"]):
                    base = fresh_head(project.repository, project.base_branch)
                    if COMMIT.fullmatch(base or "") and base != batch["base"] and not batch["operation"]:
                        return store.rebuild_batch(batch, base, uuid4().hex)
                if step := STEPS.get(batch["stage"]):
                    step(loop, project, store, batch, config)
            except UNAVAILABLE:
                block(store, batch, f"Evidence for the {batch['stage']} batch is unavailable.")


def cut(loop, project, store, config):
    if any(held for *_, held in store.landing_slot()):
        return
    base = fresh_head(project.repository, project.base_branch)
    if members := candidates(loop, project, store, base):
        store.start_batch(project.repository, base, members, uuid4().hex,
                          workflow=config["landing_batch_workflow"])


def block(store, batch, *reasons):
    if batch["blockers"] != list(reasons):
        store.update_batch(batch, blockers=list(reasons))


def guard(project, store, batch, **changes):
    return guarded(project, store, batch, partial(store.guard_batch, blockers=[], **changes))


def guarded(project, store, batch, write):
    if fresh_head(batch["repository"], project.base_branch) != batch["base"]:
        return block(store, batch, "Base moved or unavailable. Rebuild before landing.")
    rounds = store.ticket_rounds(batch["repository"])
    states = ready(rounds[member["issue"]] for member in batch["members"] if member["issue"] in rounds)
    written = write(batch, states)
    if not written:
        block(store, batch, "Reserved rounds changed or are no longer ready.")
    return written


def reserve(loop, project, store, batch, config):
    admit(loop, project, store, batch)


def build(loop, project, store, batch, config):
    members = {member["head"]: member for member in batch["members"]}
    if not all(ensure_commit(project.root, sha) for sha in (batch["base"], *members)):
        return block(store, batch, "Pinned commits are unavailable for the batch build.")
    built = build_batch(project.root, batch["base"], members)
    if built.conflicts:
        return route_conflicts(loop, project, store, batch, built.conflicts)
    guard(project, store, batch, stage="built", built_head=built.head,
          branch=branch_name(config["landing_batch_prefix"], batch))


def route_conflicts(loop, project, store, batch, conflicts):
    for member in batch["members"]:
        if fresh_head(batch["repository"], member["branch"]) != member["head"]:
            return block(store, batch, f"{label(member)} head moved or is unavailable. Rebuild before routing its conflict.")
    outcomes = split_conflicts(batch, conflicts)
    if not outcomes["coder"] and not outcomes["deferred"]:
        if current := guard(project, store, batch):
            hold_conflicts(store, current, outcomes["operator"])
        return
    split = partial(store.split_batch, request=uuid4().hex,
                    conflicts=[conflict_evidence(batch, *pair) for pairs in outcomes.values() for pair in pairs],
                    notes={member["issue"]: coder_notes(batch, conflict) for member, conflict in outcomes["coder"]},
                    failures={str(member["pull"]): member["head"] for member, _ in outcomes["operator"]})
    if guarded(project, store, batch, split):
        for outcome, pairs in outcomes.items():
            for pair in pairs:
                loop.log(f"{batch['repository']} batch {batch['generation']}: {conflict_reason(*pair)}; next: {outcome}")


def hold_conflicts(store, batch, conflicts):
    reasons = [conflict_reason(member, conflict) for member, conflict in conflicts]
    for (member, conflict), reason in zip(conflicts, reasons):
        batch = operator_failure(store, batch, conflict.head, reason)
        if not batch:
            return
    block(store, batch, *reasons)


def write_once(project, store, batch, operation, read, write, record):
    found, problem = read()
    if not found and not problem and batch["operation"] is None:
        batch = guard(project, store, batch, operation=operation)
        if not batch:
            return
        try:
            write()
        except UNAVAILABLE:
            pass
        try:
            found, problem = read()
        except UNAVAILABLE:
            found = problem = None
    if problem:
        block(store, batch, problem)
    elif not found:
        [name] = operation
        block(store, batch, f"The batch {name} is not confirmed. Fleet will not repeat it.")
    else:
        store.update_batch(batch, operation=None, blockers=[], **record(found))


def push(loop, project, store, batch, config):
    branch, head = batch["branch"], batch["built_head"]

    def read():
        found = remote_batch_head(project.root, branch)
        return found, "The remote batch branch moved." if found not in (None, head) else None

    write_once(project, store, batch, {"push": branch}, read, lambda: publish_batch(project.root, branch, head),
               lambda found: dict(stage="published", receipts=batch["receipts"] | {"push": found}))


def open_pull(loop, project, store, batch, config):
    pulls = LandingPulls(batch["repository"], batch["branch"], project.base_branch)

    def read():
        found = pulls.history()
        if found:
            return identity(found[0]), pull_problem(found, batch, project.base_branch)
        moved = remote_batch_head(project.root, batch["branch"]) != batch["built_head"]
        return None, "The remote batch branch moved or is missing." if moved else None

    write_once(project, store, batch, {"open": batch["branch"]}, read, lambda: pulls.create(*describe(batch)),
               lambda found: dict(stage="checking", pull=found,
                                  receipts=batch["receipts"] | {"open": found["number"]}))


def watch(loop, project, store, batch, config):
    found = LandingPulls(batch["repository"], batch["branch"], project.base_branch).history()
    if problem := pull_problem(found, batch, project.base_branch) if found else "The batch pull request is not listed.":
        return block(store, batch, problem)
    read = loop.tracking.fresh_runs if batch["checks"] else loop.tracking.commit_runs
    runs = read(batch["repository"], batch["built_head"]).values()
    proofs = batch_proofs.step(loop, project, store, batch, config, runs, guard)
    if proofs == "acted":
        return
    sample = select_run(runs, batch, project.base_branch)
    recorded = batch["run"]
    if recorded and (not sample or order(sample) < order(recorded)):
        block(store, batch, "Tracking does not show the recorded batch run attempt.")
    elif sample != recorded:
        store.update_batch(batch, run=sample, blockers=[])
    elif not sample or sample["status"] != "completed":
        block(store, batch)
    elif sample["conclusion"] == "success" and proofs == "passed":
        store.update_batch(batch, stage="tested", blockers=[])
    elif sample["conclusion"] == "success":
        block(store, batch)
    else:
        block(store, batch, f"Batch run {sample['id']} attempt {sample['attempt']} ended with {sample['conclusion']}.")


def merge(loop, project, store, batch, config):
    repo, branch = batch["repository"], batch["branch"]
    pulls = LandingPulls(repo, branch, project.base_branch)
    found = pulls.history()
    if not found or pull_problem(found, batch, project.base_branch):
        return block(store, batch, "Batch pull or base changed before landing.")
    pull = found[0]
    if batch["operation"] == {"ready": pull["number"]}:
        return store.update_batch(batch, operation=None, blockers=[])
    if pull.get("baseRefOid") != batch["base"] or batch["operation"] is not None:
        return block(store, batch, "Batch base or pending operation changed before landing.")
    if batch["stage"] == "merge_ready":
        return store.update_batch(batch, stage="tested")
    if branch != branch_name(config["landing_batch_prefix"], batch) or config["repository"] != repo:
        return block(store, batch, "Batch generation or repository changed.")
    if pull["isDraft"]:
        if guard(project, store, batch, operation={"ready": pull["number"]}):
            pulls.cli("ready", pull["number"])
        return
    if pull["mergeable"] != "MERGEABLE" or pull["mergeStateStatus"] != "CLEAN":
        return block(store, batch, "The batch pull is not mergeable.")
    tree = batch_tree(project.root, batch)
    if not (batch := admit(loop, project, store, batch)):
        return
    try:
        submit(loop, project, store, batch, config, pulls, pull, tree)
    except UNAVAILABLE:
        block(store, batch, "Final batch proof unavailable.")


def submit(loop, project, store, batch, config, pulls, pull, tree):
    repo, head = batch["repository"], batch["built_head"]
    pending, rows = pulls.required_checks(pull)
    contexts = pulls.required_contexts(pull)
    try:
        runs = {run["id"]: run for run in loop.tracking.fresh_runs(repo, head).values()}
    except UNAVAILABLE:
        return store.update_batch(batch, stage="tested", blockers=["Final batch proof unavailable."])
    sample = select_run(runs.values(), batch, project.base_branch)
    if sample and order(sample) > order(batch["run"]):
        return store.update_batch(batch, stage="checking", run=sample, blockers=[])
    selected = batch_proofs.selection(project, batch, config)
    kind, *reason = ("blocked", batch_proofs.INCOMPLETE) if selected is None else next_proof(
        batch, project.base_branch, selected, runs.values())
    if kind in ("dispatch", "pin"):
        return store.update_batch(batch, stage="checking", blockers=[])
    if kind != "passed":
        return store.update_batch(batch, stage="tested", blockers=reason or ["An extra proof is still running."])
    rows = [dict(row, id=metadata.run_id(row)) for row in rows]
    if pending or not proofs_pass(batch, project.base_branch, runs, contexts, rows, selected):
        return store.update_batch(batch, stage="tested", blockers=["Batch PR checks or extra proofs changed."])
    if (pulls.history() != [pull] or any(fresh_head(repo, m["branch"]) != m["head"] for m in batch["members"])
            or metadata.configuration(project) != config):
        return block(store, batch, "Batch inputs changed before merge.")
    if guard(project, store, batch, stage="merging", operation={"merge": pull["number"]},
             receipts=batch["receipts"] | {"tree": tree}):
        pulls.cli("merge", pull["number"], "--merge", "--match-head-commit", head)


STEPS = {"reserved": reserve, "admitted": build, "built": push, "published": open_pull, "checking": watch,
         "tested": merge, "merge_ready": merge, "merged": batch_settle.reconcile}
