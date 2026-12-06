"""Run work-folder sweeps away from the loop and report each result once."""

from fleet.loop.run.inputs import TrackingError
from fleet.loop.work import sweep


def run_sweep(project, tracking, results, lock, now):
    def lookup(prefix):
        try:
            return tracking.issues_by_prefix(project.repository, prefix)
        except TrackingError as error:
            raise OSError(str(error)) from error

    try:
        result = sweep(project.root, project.work_dir, lookup, now)
    except OSError as error:
        result = {"errors": [str(error)]}
    with lock:
        results.setdefault(project.repository, []).append(result)


def check_sweep(project, tracking, submit, results, lock, now):
    state = submit((project.repository, "sweep", 0, "loop", 0),
                   lambda: run_sweep(project, tracking, results, lock, now))
    with lock:
        done = results.pop(project.repository, [])
    last = {"closed": [], "strays": [], **done[-1]} if done else {}
    for key in ("removed", "errors"):
        last[key] = [item for result in done for item in result.get(key, [])]
    return {"repository": project.repository, "issue": 0, "role": "loop", "kind": "sweep", "attempt": 0,
            "tier": "-", "state": state, **last}
