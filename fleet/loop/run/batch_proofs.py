from uuid import uuid4

from fleet.github.batch import proof_paths
from fleet.github.checkout import ensure_commit
from fleet.github.proofs import dispatch
from fleet.loop.decide.batch_proofs import next_proof, select_proofs
from fleet.loop.decide.workflow_trigger import INPUT, dispatchable
from fleet.loop.run.batch_admission import UNAVAILABLE

INCOMPLETE = "The changed paths for extra proof selection are incomplete."


def selection(project, batch, config):
    extras = config.get("landing_batch_extra_workflows", {})
    if not extras:
        return []
    if not all(ensure_commit(project.root, sha) for sha in (batch["base"], batch["built_head"])):
        return None
    return select_proofs(extras, *proof_paths(project.root, batch["base"], batch["built_head"], extras))


def step(loop, project, store, batch, config, runs, guard):
    chosen = selection(project, batch, config)
    if chosen is None:
        return hold(store, batch, INCOMPLETE)
    kind, *rest = next_proof(batch, project.base_branch, chosen, runs)
    if kind == "blocked":
        return hold(store, batch, *rest)
    if kind == "pin":
        workflow, pin = rest
        store.update_batch(batch, checks=batch["checks"] | {workflow: pin}, blockers=[])
        return "acted"
    if kind == "dispatch":
        return send(loop, project, store, batch, rest[0], guard)
    return kind


def send(loop, project, store, batch, workflow, guard):
    repo, ref = batch["repository"], batch["branch"]
    if not dispatchable(loop.tracking.dispatch_workflow(repo, workflow), workflow):
        return hold(store, batch, f"Extra proof {workflow} is not dispatchable from the default branch.")
    pin = {"ref": ref, "key": uuid4().hex, "id": None, "attempt": None}
    saved = guard(project, store, batch, checks=batch["checks"] | {workflow: pin})
    if saved:
        try:
            run = dispatch(repo, workflow, ref, {INPUT: pin["key"]})
        except UNAVAILABLE:
            run = None
        if run:
            store.update_batch(saved, checks=saved["checks"] | {workflow: pin | {"id": run}})
    return "acted"


def hold(store, batch, reason):
    if batch["blockers"] != [reason]:
        store.update_batch(batch, blockers=[reason])
    return "acted"
