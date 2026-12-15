from functools import partial
from uuid import uuid4

from fleet.github.batch import build_batch, publish_batch, remote_batch_head
from fleet.github.checkout import ensure_commit
from fleet.github.landing import LandingPulls
from fleet.loop.decide.batch_admission import ready
from fleet.loop.decide.batch_run import (branch_name, coder_notes, conflict_evidence, conflict_reason, describe, drifted,
                                         identity, label, order, pull_problem, select_run, split_conflicts)
from fleet.loop.run import metadata
from fleet.loop.run.batch_admission import UNAVAILABLE, admit, candidates, operator_failure
from fleet.loop.run.settlement import fresh_head
from fleet.store import open_project


def advance(loop, project):
    """Take one persisted step. Call it off the loop thread; it never merges."""
    config = metadata.configuration(project)
    if not config.get("landing_batch_prefix"):
        return
    with open_project(project.database) as store:
        batch = store.landing_batch()
        if not batch:
            cut(loop, project, store, config)
        elif batch["repository"] == project.repository and (step := STEPS.get(batch["stage"])):
            try:
                if drifted(batch, project.base_branch, config):
                    return block(store, batch, "The configured base branch or batch workflow changed after the cut.")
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
    runs = loop.tracking.commit_runs(batch["repository"], batch["built_head"]).values()
    sample = select_run(runs, batch, project.base_branch)
    recorded = batch["run"]
    if recorded and (not sample or order(sample) < order(recorded)):
        block(store, batch, "Tracking does not show the recorded batch run attempt.")
    elif sample != recorded:
        store.update_batch(batch, run=sample, blockers=[])
    elif not sample or sample["status"] != "completed":
        block(store, batch)
    elif sample["conclusion"] == "success":
        store.update_batch(batch, stage="tested", blockers=[])
    else:
        block(store, batch, f"Batch run {sample['id']} attempt {sample['attempt']} ended with {sample['conclusion']}.")


STEPS = {"reserved": reserve, "admitted": build, "built": push, "published": open_pull, "checking": watch}
