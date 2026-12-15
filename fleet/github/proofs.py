from urllib.parse import quote

from fleet.github.client import GitHub


def dispatch(repo, workflow, ref, inputs, github=None):
    path = f"repos/{repo}/actions/workflows/{quote(workflow, safe='')}/dispatches"
    reply = (github or GitHub()).rest("POST", path, {"ref": ref, "inputs": inputs, "return_run_details": True})
    run = reply.get("workflow_run_id")
    return run if type(run) is int and run > 0 else None
