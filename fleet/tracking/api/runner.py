import re
from base64 import b64decode

from fleet.store.runs import FIELDS, list_runs, record_page, record_report, record_run, reserve_run, runner_state, valid_red

from .state import APIError

BODY_LIMIT = 900_000
OUTCOMES = ("pass", "fail", "not run")


def write_runner(tracking, repo, body):
    database = tracking.project(repo).database
    if body.keys() == {"reserve"}:
        run = body["reserve"]
        if (not isinstance(run, dict) or run.keys() != {"id", "sha", "started_at", "deadline"}
                or not _identity(run) or not _seconds(run["deadline"]) or run["deadline"] < run["started_at"]):
            raise APIError(400, "Expected a full-suite reservation")
        return {"pending": reserve_run(database, run)}
    if body.keys() in ({"id", "page", "data"}, {"id", "page", "data", "confirmation"}):
        ident, page = body["id"], body["page"]
        confirmation = body.get("confirmation", False)
        try:
            if not _id(ident) or not _page(page) or type(confirmation) is not bool:
                raise ValueError
            data = b64decode(body["data"], validate=True)
            if not data:
                raise ValueError
        except (TypeError, ValueError):
            raise APIError(400, "Expected a full-suite red evidence page") from None
        if not record_page(database, ident, page, data, confirmation=confirmation):
            raise APIError(409, "Full-suite run is no longer pending")
        return {"page": page}
    if "report_pages" in body:
        return _write_report(database, body)
    pages = None
    if "pages" in body and "red" not in body:
        pages = body.pop("pages")
        if not _page(pages) or body.get("outcome") != "fail":
            raise APIError(400, "Expected a full-suite red evidence page count")
        body["red"] = []
    if not _valid(body):
        raise APIError(400, "Expected one full-suite run")
    try:
        dropped = record_run(database, body, pages=pages, require_pending=True)
    except ValueError as error:
        raise APIError(400, str(error)) from None
    if dropped is None:
        raise APIError(409, "Full-suite run is no longer pending")
    _remove_logs(database, dropped)
    return {"recorded": body["id"]}


def _write_report(database, body):
    pages = body.pop("report_pages")
    deadline = body.pop("confirm_deadline", None)
    confirmation = body.pop("confirmation", False)
    if ("red" in body or not _page(pages) or type(confirmation) is not bool
            or (deadline is not None if confirmation else not _seconds(deadline))
            or not _valid(body | {"red": []}, confirmation=confirmation)
            or not confirmation and deadline < body["started_at"]):
        raise APIError(400, "Expected a full-suite file report")
    try:
        state, dropped = record_report(database, body, pages=pages, confirm_deadline=deadline,
                                       confirmation=confirmation)
    except ValueError as error:
        raise APIError(400, str(error)) from None
    if state is None:
        raise APIError(409, "Full-suite run is no longer pending")
    _remove_logs(database, dropped)
    return {state: body["id"]}


def _remove_logs(database, dropped):
    for location in dropped:
        (database.parent / location).unlink(missing_ok=True)


def read_runner(tracking, repo, params):
    database = tracking.project(repo).database
    if "state" in params:
        if params != {"state": "1"}:
            raise APIError(400, "Expected state=1")
        return runner_state(database)
    sha, ident, log = params.get("sha"), params.get("run"), params.get("log")
    if sha is not None and not re.fullmatch(r"[0-9a-f]{7,40}", sha) or log not in (None, "1", "confirmation"):
        raise APIError(400, "Expected a commit SHA and log=1 or log=confirmation")
    if ident is not None and (sha is not None or not _id(ident)):
        raise APIError(400, "Expected a run ID without a commit SHA")
    runs = [run for run in list_runs(database)
            if (sha is None or run["sha"].startswith(sha)) and ident in (None, run["id"])]
    if log is None:
        return {"runs": runs}
    if not runs:
        raise APIError(404, "No matching full-suite run is recorded")
    run = runs[0]
    location = (run["comparison"] or {}).get("confirmation_log") if log == "confirmation" else run["log"]
    path = database.parent / location if location else None
    text = path.read_text(encoding="utf-8", errors="replace") if path and path.is_file() else None
    return {"run": run, "log": text}


def _id(ident):
    return isinstance(ident, str) and re.fullmatch(r"[0-9a-f]{32}", ident) is not None


def _page(number):
    return type(number) is int and 0 < number < 2**63


def _seconds(seconds):
    return type(seconds) in (int, float) and 0 <= seconds < 2**63


def _identity(body):
    return (_id(body["id"]) and isinstance(body["sha"], str) and re.fullmatch(r"[0-9a-f]{40}", body["sha"])
            and _seconds(body["started_at"]))


def _valid(body, *, confirmation=False):
    return (body.keys() == set(FIELDS) and _identity(body) and _seconds(body["duration"])
            and body["outcome"] in OUTCOMES
            and (body["reason"] is None or isinstance(body["reason"], str))
            and body["log"] in (None, f"runner/{body['id']}{'-confirm' if confirmation else ''}.log")
            and valid_red(body["red"]))
