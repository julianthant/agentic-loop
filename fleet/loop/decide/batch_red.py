import re
from pathlib import Path

from fleet.loop.decide.batch_run import label, select_run
from fleet.loop.decide.ci_steps import before_check
from fleet.loop.escalation import RED

INFRASTRUCTURE = re.compile(r"Set up job|Run actions/(?:checkout|setup-node|setup-python)@[\w./-]+")


def failure_kind(job):
    steps = job.get("steps")
    if not isinstance(steps, list) or not steps or not all(isinstance(step, dict) for step in steps):
        return "unclear"
    failed = [step for step in steps if step.get("conclusion") in RED]
    if any(not before_check(step) for step in failed):
        return "check"
    if all(map(before_check, steps)):
        proven = failed and all(INFRASTRUCTURE.fullmatch(step["name"]) for step in failed)
        return "infrastructure" if proven else "unclear"
    return "check" if job["conclusion"] == "timed_out" else "unclear"


def classify(run, jobs):
    """Only evidence from this exact attempt can prove a red check or a failure before the checks."""
    if run["conclusion"] not in RED or any(
            job.get("run_id") != run["id"] or job.get("head_sha") != run["head"] or job.get("status") != "completed"
            or job.get("conclusion") in RED and job.get("run_attempt") != run["attempt"] for job in jobs):
        return "unclear"
    kinds = {failure_kind(job) for job in jobs if job.get("conclusion") in RED}
    if "check" in kinds:
        return "check"
    return "infrastructure" if kinds == {"infrastructure"} else "unclear"


def red_runs(batch, base_branch, runs, rows):
    found = {}
    for row in rows:
        run = runs.get(row["id"])
        if row["bucket"] != "fail" or not run:
            continue
        latest = select_run(runs.values(), batch, base_branch, workflow=Path(run["path"]).name)
        if latest and latest["id"] == run["id"] and latest["status"] == "completed" and latest["conclusion"] in RED:
            found[latest["id"]] = latest
    return list(found.values())


def halves(members):
    middle = (len(members) + 1) // 2
    return members[:middle], members[middle:]


def coder_notes(batch, member, jobs, reports):
    return "\n".join((f"Batch CI failed on {batch['built_head']}, which holds only {label(member)} at "
                      f"{member['head']} merged into {batch['base']}.", f"Failed jobs: {', '.join(jobs)}", *reports))
