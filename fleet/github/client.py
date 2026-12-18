import json
import re
import subprocess
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote, urlencode

from fleet.config.project import load_project
from fleet.github.cards import CardWriter
from fleet.post_signature import signed

CARD_FIELD = """
query CardField($item: ID!, $field: String!) {
  node(id: $item) { ... on ProjectV2Item {
    id isArchived
    current: fieldValueByName(name: $field) {
      ... on ProjectV2ItemFieldTextValue { text }
      ... on ProjectV2ItemFieldSingleSelectValue { name }
    }
    project { id field(name: $field) {
      ... on ProjectV2Field { id dataType }
      ... on ProjectV2SingleSelectField { id dataType options { id name } }
    } }
  } }
}
"""


class GitHubError(RuntimeError):
    pass


def gh(args, payload):
    try:
        return subprocess.run(["gh", *args], input=payload, capture_output=True, timeout=60, check=False)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise GitHubError(f"gh did not finish: {error}") from error


class GitHub:
    def __init__(self, run=gh):
        self._run = run

    def rest(self, method, path, fields=None, *, response_type=dict):
        result = self._run(["api", "--method", method, path, "--input", "-"], json.dumps(fields or {}).encode())
        data = _json(result.stdout)
        if result.returncode != 0 or not isinstance(data, response_type):
            raise GitHubError(f"GitHub {method} {path} failed: {_message(data, result)}")
        return data

    def graphql(self, query, variables, *, partial=False):
        payload = json.dumps({"query": query, "variables": variables}).encode()
        result = self._run(["api", "graphql", "--input", "-", "--include"], payload)
        headers, _, raw = result.stdout.replace(b"\r\n", b"\n").partition(b"\n\n")
        body = _json(raw if headers.startswith(b"HTTP/") else result.stdout)
        data = body.get("data") if isinstance(body, dict) else None
        errors = body.get("errors") or [] if isinstance(body, dict) else []
        missing = {tuple(error.get("path") or ()) for error in errors if isinstance(error, dict)}
        if not isinstance(data, dict) or errors and not (partial and all(missing)):
            message = _message(body, result)
            if "rate limit" in message.lower() or any(
                    isinstance(error, dict) and error.get("type") == "RATE_LIMITED" for error in errors):
                reset = re.search(rb"(?im)^x-ratelimit-reset:[ \t]*([0-9]{1,10})$", headers)
                message = "rate limit reached" + (f", reset_at={int(reset[1])}" if reset else "")
            raise GitHubError(f"GitHub GraphQL failed: {message}")
        return (data, missing) if partial else data

    def comment(self, repo, number, body, *, by):
        return self.rest("POST", f"repos/{repo}/issues/{number}/comments", {"body": signed(body, by)})["html_url"]

    def branch_head(self, repo, branch):
        ref = self.rest("GET", f"repos/{repo}/git/ref/heads/{quote(branch)}")
        return (ref.get("object") or {}).get("sha")

    def workflow_runs(self, repo, workflow, commit):
        query = urlencode({"head_sha": commit, "per_page": 100})
        path = f"repos/{repo}/actions/workflows/{quote(workflow, safe='')}/runs?{query}"
        result = self.rest("GET", path)
        rows = result.get("workflow_runs")
        if not isinstance(rows, list) or result.get("total_count") != len(rows):
            raise GitHubError(f"GitHub did not return a complete list of runs for {commit}")
        return rows

    def rerun_failed_jobs(self, repo, run_id):
        path = f"repos/{repo}/actions/runs/{run_id}/rerun-failed-jobs"
        result = self._run(["api", "--method", "POST", path], b"")
        if result.returncode:
            raise GitHubError(f"GitHub POST {path} failed: {_message(_json(result.stdout), result)}")

    def delete_branch(self, repo, branch, project_root):
        config = load_project(Path(project_root))
        if config["repository"].casefold() != repo.casefold():
            raise GitHubError(f"{project_root} is not the project of {repo}")
        if branch in {config["base_branch"], config["staging_branch"], config["production_branch"]}:
            raise GitHubError(f"refusing to delete {repo}'s {branch} branch")
        result = self._run(["api", "--method", "DELETE", f"repos/{repo}/git/refs/heads/{quote(branch)}"], b"")
        if result.returncode == 0:
            return True
        body = _json(result.stdout)
        if isinstance(body, dict) and body.get("message") == "Reference does not exist":
            return False
        raise GitHubError(f"GitHub DELETE branch {branch} failed: {_message(body, result)}")

    def set_card_field(self, item_id, field, value):
        CardWriter(self._card_read, self._card_mutate)(item_id, field, value)

    def _card_read(self, item_id, field_name):
        return SimpleNamespace(status=200, data={"data": self.graphql(CARD_FIELD, {"item": item_id, "field": field_name})})

    def _card_mutate(self, query, variables):
        return SimpleNamespace(status=200, data={"data": self.graphql(query, variables)})


def _json(raw):
    try:
        return json.loads(raw or b"null")
    except (ValueError, UnicodeError):
        return None


def _message(body, result):
    if isinstance(body, dict):
        if body.get("message"):
            return body["message"]
        messages = [error.get("message") for error in body.get("errors") or [] if isinstance(error, dict)]
        if any(messages):
            return "; ".join(filter(None, messages))
    stderr = result.stderr.decode(errors="replace").strip() if isinstance(result.stderr, bytes) else result.stderr
    return stderr or f"exit {result.returncode}"
