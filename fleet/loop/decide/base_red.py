import json
from pathlib import Path

from fleet.github.client import GitHub
from fleet.loop.escalation import RED, timestamp
from fleet.store import open_project

BASE_WAIT = "Waiting on: base"


def waiting(state):
    return state.state in ("ci_failed", "landing_retry") and (state.blocked or "").startswith(BASE_WAIT)


def check(name, workflow=None, path=None):
    return {"name": name, "workflow": workflow or None, "path": path or None}


def job_checks(tracking, repo, run):
    path = Path(run.get("path") or "").name
    return [check(job["name"], run.get("name"), path) for job in tracking.jobs(repo, run["id"])
            if job.get("conclusion") in RED]


def row_checks(rows):
    return [check(row["name"], row.get("workflow")) for row in rows]


def failed_rows(pulls, pull, stale):
    _, rows = pulls.required_checks(pull)
    return [row for row in rows if row["bucket"] in ("fail", "cancel") and not stale(row)]


def conclusions(tracking, repo, branch, sha):
    runs = sorted((run for run in tracking.commit_runs(repo, sha).values()
                   if run.get("head_sha") == sha and run.get("head_branch") == branch
                   and run.get("event") != "pull_request"),
                  key=lambda run: (timestamp(run.get("created_at")), run.get("run_number") or 0, run.get("run_attempt") or 0))
    found = {}
    for run in runs:
        for job in tracking.jobs(repo, run["id"]):
            if job.get("status") == "completed":
                found[Path(run.get("path") or "").name, run.get("name"), job["name"]] = job.get("conclusion")
    return found


def conclusion(found, wanted):
    matches = [result for (path, workflow, name), result in found.items() if name == wanted["name"]
               and wanted["path"] in (None, path) and wanted["workflow"] in (None, workflow)]
    return matches[0] if len(matches) == 1 else None


def all_red(found, checks):
    return bool(checks) and all(conclusion(found, wanted) in RED for wanted in checks)


def park(tracking, state, branch, run=None, rows=(), more=None):
    base = state.landing_base
    if not base or run is None and not rows:
        return None, {}
    checks = (job_checks(tracking, state.repository, run) if run else []) + row_checks(rows)
    found = conclusions(tracking, state.repository, branch, base)
    if not all_red(found, checks) or more and not all_red(found, checks := checks + row_checks(more())):
        return None, {}
    names = ", ".join(sorted({wanted["name"] for wanted in checks}))
    reason = f"{BASE_WAIT} {base} also fails {names}. The round resumes when the base runs them green."
    return reason, {"base_red": {"base": base, "checks": checks}}


def resume(loop, project, state):
    checks = (json.loads(state.failure or "{}").get("base_red") or {}).get("checks")
    head = GitHub().branch_head(project.repository, project.base_branch) if checks else None
    found = conclusions(loop.tracking, state.repository, project.base_branch, head) if head else {}
    if checks and head and all(conclusion(found, wanted) == "success" for wanted in checks):
        with open_project(project.database) as store:
            if store.match_unleased_round(state):
                store.hold_round(state, None, replace=state.blocked)
