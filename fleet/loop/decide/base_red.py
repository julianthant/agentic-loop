import json

from fleet.github.client import GitHub
from fleet.loop.escalation import RED, timestamp
from fleet.store import open_project

BASE_WAIT = "Waiting on: base"


def waiting(state):
    return state.state == "landing_retry" and (state.blocked or "").startswith(BASE_WAIT)


def conclusions(tracking, repo, branch, sha):
    runs = sorted((run for run in tracking.commit_runs(repo, sha).values()
                   if run.get("head_sha") == sha and run.get("head_branch") == branch
                   and run.get("event") != "pull_request"),
                  key=lambda run: (timestamp(run.get("created_at")), run.get("run_number") or 0, run.get("run_attempt") or 0))
    found = {}
    for run in runs:
        for job in tracking.jobs(repo, run["id"]):
            if job.get("status") == "completed":
                found[job["name"]] = job.get("conclusion")
    return found


def park(tracking, state, branch, failed):
    base = state.landing_base
    if not base or not failed:
        return None, {}
    found = conclusions(tracking, state.repository, branch, base)
    if not all(found.get(name) in RED for name in failed):
        return None, {}
    reason = f"{BASE_WAIT} {base} also fails {', '.join(failed)}. The round resumes when the base runs them green."
    return reason, {"base_red": {"base": base, "checks": failed}}


def resume(loop, project, state):
    checks = (json.loads(state.failure or "{}").get("base_red") or {}).get("checks")
    head = GitHub().branch_head(project.repository, project.base_branch) if checks else None
    found = conclusions(loop.tracking, state.repository, project.base_branch, head) if head else {}
    if checks and head and all(found.get(name) == "success" for name in checks):
        with open_project(project.database) as store:
            if store.match_unleased_round(state):
                store.hold_round(state, None, replace=state.blocked)
