import json

from fleet.loop.decide import base_red
from fleet.store import open_project


def conclusions(tracking, repo, branch, sha):
    runs = base_red.latest_runs(tracking.commit_runs(repo, sha).values(), branch, sha)
    return base_red.results((run, tracking.jobs(repo, run["id"])) for run in runs)


def failed_rows(pulls, pull, stale):
    _, rows = pulls.required_checks(pull)
    return [row for row in rows if row["bucket"] in ("fail", "cancel") and not stale(row)]


def park(tracking, state, branch, run=None, rows=(), more=None):
    base = state.landing_base
    if not base or run is None and not rows:
        return None, {}
    checks = (base_red.job_checks(run, tracking.jobs(state.repository, run["id"])) if run else []) + base_red.row_checks(rows)
    found = conclusions(tracking, state.repository, branch, base)
    return base_red.park(found, base, checks, more and (lambda: base_red.row_checks(more())))


def resume(loop, project, state):
    saved = (json.loads(state.failure or "{}").get("base_red") or {}).get("checks")
    head = loop.tracking.heads(project.repository).get(project.base_branch) if saved else None
    if head and base_red.green(conclusions(loop.tracking, state.repository, project.base_branch, head), saved):
        with open_project(project.database) as store:
            if store.match_unleased_round(state):
                store.hold_round(state, None, replace=state.blocked)
