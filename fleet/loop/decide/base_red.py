from pathlib import Path

from fleet.loop.escalation import RED, timestamp

BASE_WAIT = "Waiting on: base"


def waiting(state):
    return state.state in ("ci_failed", "landing_retry") and (state.blocked or "").startswith(BASE_WAIT)


def check(name, workflow=None, path=None):
    return {"name": name, "workflow": workflow or None, "path": path or None}


def workflow_of(run):
    return Path(run.get("path") or "").name, run.get("name")


def job_checks(run, jobs):
    path, workflow = workflow_of(run)
    return [check(job["name"], workflow, path) for job in jobs if job.get("conclusion") in RED]


def row_checks(rows):
    return [check(row["name"], row.get("workflow")) for row in rows]


def latest_runs(runs, branch, sha):
    latest = {}
    for run in runs:
        if run.get("head_sha") != sha or run.get("head_branch") != branch or run.get("event") == "pull_request":
            continue
        order = (timestamp(run.get("created_at")), run.get("run_number") or 0, run.get("run_attempt") or 0)
        if workflow_of(run) not in latest or order > latest[workflow_of(run)][0]:
            latest[workflow_of(run)] = (order, run)
    return [run for _, run in latest.values()]


def results(sampled):
    found = {}
    for run, jobs in sampled:
        path, workflow = workflow_of(run)
        for job in jobs:
            done = job.get("status") == "completed"
            found[path, workflow, job["name"]] = job.get("conclusion") if done else None
    return found


def resolve(found, wanted):
    keys = [key for key in found if key[2] == wanted["name"] and wanted["path"] in (None, key[0])
            and wanted["workflow"] in (None, key[1])]
    return keys[0] if len(keys) == 1 else None


def resolved_red(found, checks):
    keys = [resolve(found, wanted) for wanted in checks]
    if not checks or any(key is None or found[key] not in RED for key in keys):
        return None
    return [{"name": name, "workflow": workflow, "path": path} for path, workflow, name in dict.fromkeys(keys)]


def park(found, base, checks, more=None):
    resolved = resolved_red(found, checks)
    if resolved and more is not None:
        resolved = resolved_red(found, checks + more())
    if not resolved:
        return None, {}
    names = ", ".join(sorted({wanted["name"] for wanted in resolved}))
    reason = f"{BASE_WAIT} {base} also fails {names}. The round resumes when the base runs them green."
    return reason, {"base_red": {"base": base, "checks": resolved}}


def green(found, saved):
    return bool(saved) and all(found.get((wanted["path"], wanted["workflow"], wanted["name"])) == "success"
                               for wanted in saved)
