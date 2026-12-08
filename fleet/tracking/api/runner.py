import re

from fleet.store.runs import FIELDS, list_runs, record_run

from .state import APIError

BODY_LIMIT = 900_000
OUTCOMES = ("pass", "fail", "not run")


def write_runner(tracking, repo, body):
    database = tracking.project(repo).database
    if not _valid(body):
        raise APIError(400, "Expected one full-suite run")
    for location in record_run(database, body):
        (database.parent / location).unlink(missing_ok=True)
    return {"recorded": body["id"]}


def read_runner(tracking, repo, params):
    database = tracking.project(repo).database
    sha, log = params.get("sha"), params.get("log")
    if sha is not None and not re.fullmatch(r"[0-9a-f]{7,40}", sha) or log not in (None, "1"):
        raise APIError(400, "Expected a commit SHA and log=1")
    runs = [run for run in list_runs(database) if sha is None or run["sha"].startswith(sha)]
    if log is None:
        return {"runs": runs}
    if not runs:
        raise APIError(404, "No full-suite run is recorded for that commit")
    path = runs[0]["log"] and database.parent / runs[0]["log"]
    text = path.read_text(encoding="utf-8", errors="replace") if path and path.is_file() else None
    return {"run": runs[0], "log": text}


def _valid(body):
    if body.keys() != set(FIELDS):
        return False
    ident, red = body["id"], body["red"]
    return (isinstance(ident, str) and re.fullmatch(r"[0-9a-f]{32}", ident) is not None
            and isinstance(body["sha"], str) and re.fullmatch(r"[0-9a-f]{40}", body["sha"]) is not None
            and all(type(body[key]) in (int, float) and body[key] >= 0 for key in ("started_at", "duration"))
            and body["outcome"] in OUTCOMES
            and (body["reason"] is None or isinstance(body["reason"], str))
            and body["log"] in (None, f"runner/{ident}.log")
            and isinstance(red, list) and all(
                isinstance(row, dict) and row.keys() == {"path", "error"}
                and all(isinstance(value, str) for value in row.values()) for row in red))
