import base64
import binascii
from urllib.parse import quote

from fleet.github.client import GitHub


def dispatchable(repo, workflow, github=None):
    github = github or GitHub()
    found = github.rest("GET", f"repos/{repo}/actions/workflows/{quote(workflow, safe='')}")
    if found.get("state") != "active" or found.get("path") != f".github/workflows/{workflow}":
        return False
    branch = github.rest("GET", f"repos/{repo}").get("default_branch")
    if not isinstance(branch, str) or not branch:
        return False
    file = github.rest("GET", f"repos/{repo}/contents/.github/workflows/{quote(workflow)}?ref={quote(branch, safe='')}")
    if file.get("encoding") != "base64" or not isinstance(file.get("content"), str):
        return False
    try:
        text = base64.b64decode(file["content"]).decode()
    except (binascii.Error, UnicodeDecodeError):
        return False
    return "workflow_dispatch" in text


def dispatch(repo, workflow, ref, github=None):
    path = f"repos/{repo}/actions/workflows/{quote(workflow, safe='')}/dispatches"
    reply = (github or GitHub()).rest("POST", path, {"ref": ref, "return_run_details": True})
    run = reply.get("workflow_run_id")
    return run if type(run) is int and run > 0 else None
