from fleet.loop.run._receipt import MISMATCH, receipt_candidates, resolve_receipt, settle_merged
from fleet.loop.run.closed import clean_settled


def finish_merged(loop, project, state, store, row):
    repo, issue = state.key
    numbers = {resource.identity for resource in store.owned(issue) if resource.kind == "pr"}
    pulls = receipt_candidates(loop.tracking, repo, numbers, row.get("pull_request"))
    action, pull = resolve_receipt(state, pulls, default_base=project.base_branch, require_base=True, root=project.root)
    if action in ("none", "open"):
        return False
    if action == "mismatch":
        store.hold_round(state, MISMATCH, replace=state.blocked)
    elif settle_merged(store, state, pull):
        clean_settled(project, row, pull, loop.tracking, loop.orcas, loop._down(), loop.log, store)
    return True
