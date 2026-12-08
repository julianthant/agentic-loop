import re

from fleet.config.project import load_project
from fleet.loop.escalation import timestamp

EDIT_RECHECK_SECONDS = 120


def configuration(project):
    return load_project(project.root) if (project.root / "fleet.toml").is_file() else {}


def check_ids(row):
    found = re.search(r"/actions/runs/([0-9]+)/job/([0-9]+)", row.get("link") or "")
    return (int(found[1]), found[2]) if found else (None, None)


def check_job(row):
    return check_ids(row)[1]


def metadata_source(project):
    return configuration(project).get("metadata_source", "event")


def stale(project, pull, run, started):
    created = timestamp(run.get("created_at")) if metadata_source(project) == "event" else timestamp(started)
    edited = timestamp(pull.get("lastEditedAt"))
    return bool(edited) and created <= edited


def row_stale(project, pull, runs, row):
    return stale(project, pull, runs.get(check_ids(row)[0]) or {}, row.get("startedAt"))


def recheck(loop, project, state, pulls, pull, runs, jobs):
    runs = runs.values() if isinstance(runs, dict) else [runs]
    edited = timestamp(pull.get("lastEditedAt"))
    if loop.clock() - edited < EDIT_RECHECK_SECONDS:
        return
    if any(run.get("status") != "completed" and timestamp(run.get("created_at")) > edited for run in runs):
        return
    key = (pulls.repo, pull["number"], state.head_sha)
    asked = loop._metadata_requests.get(key)
    if metadata_source(project) == "event":
        if asked is None:
            loop._metadata_requests[key] = loop.clock()
            pulls.touch(pull["number"], pull["title"], pull["body"])
        return
    if asked is not None and loop.clock() - asked < EDIT_RECHECK_SECONDS:
        return
    if not configuration(project).get("allow_ci_rerun", True) or not all(jobs):
        return "PR metadata is stale and Fleet cannot rerun it for this project"
    loop._metadata_requests[key] = loop.clock()
    for job in jobs:
        pulls.github.rerun_job(pulls.repo, job)
    return None
