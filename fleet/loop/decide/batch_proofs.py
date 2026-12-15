from fleet.loop.decide.batch_run import matching_runs, order


def select_proofs(extras, changed, matches):
    if not extras:
        return []
    if not changed or not isinstance(matches, dict) or matches.keys() != extras.keys():
        return None
    if any(not isinstance(paths, list) for paths in matches.values()):
        return None
    return [name for name in extras if matches[name]]


def next_proof(batch, base_branch, selected, runs):
    runs = list(runs)
    if set(batch["checks"]) - set(selected):
        return "blocked", "The extra proof selection changed after Fleet dispatched a proof."
    waiting = False
    for workflow in selected:
        action = _proof(batch, base_branch, workflow, runs)
        if action != ("passed",) and action != ("waiting",):
            return action
        waiting = waiting or action == ("waiting",)
    return ("waiting",) if waiting else ("passed",)


def _proof(batch, base_branch, workflow, runs):
    pin = batch["checks"].get(workflow)
    found = matching_runs(runs, batch, base_branch, workflow=workflow, event="workflow_dispatch")
    if pin is None:
        if found:
            return "blocked", f"A {workflow} run on the batch head exists that Fleet did not dispatch."
        return "dispatch", workflow
    if pin.get("ref") != batch["branch"] or not isinstance(pin.get("key"), str) or not pin["key"]:
        return "blocked", f"The {workflow} proof has no correlation for this batch branch."
    if len({run["id"] for run in found}) > 1:
        return "blocked", f"More than one {workflow} run exists on the batch head."
    mine = [run for run in found if pin["id"] in (None, run["id"])]
    if not mine:
        if pin["id"] is None:
            return "blocked", f"The {workflow} dispatch is not confirmed. Fleet will not repeat it."
        return "blocked", f"Tracking does not show {workflow} run {pin['id']}."
    titles = {run.get("id"): run.get("display_title") for run in runs}
    if pin["key"] not in (titles.get(mine[0]["id"]) or ""):
        return "blocked", f"The {workflow} run on the batch head cannot be tied to Fleet's dispatch."
    latest = max(mine, key=order)
    if pin["id"] is None or pin["attempt"] is None or latest["attempt"] > pin["attempt"]:
        return "pin", workflow, dict(pin, id=latest["id"], attempt=latest["attempt"])
    if latest["attempt"] < pin["attempt"]:
        return "blocked", f"Tracking does not show the recorded {workflow} attempt."
    if latest["status"] != "completed":
        return ("waiting",)
    if latest["conclusion"] != "success":
        return "blocked", (f"Extra proof {workflow} run {latest['id']} attempt {latest['attempt']} "
                           f"ended with {latest['conclusion']}.")
    return ("passed",)
