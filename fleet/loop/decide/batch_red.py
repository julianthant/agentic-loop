import re
from pathlib import Path

from fleet.loop.decide.batch_run import label, select_run
from fleet.loop.decide.ci_steps import before_check
from fleet.loop.escalation import RED

INFRASTRUCTURE = re.compile(r"Set up job|Run actions/(?:checkout|setup-node|setup-python)@[\w./-]+")
PASSED = frozenset({"success", "neutral", "skipped"})


def failure_kind(job):
    steps = job.get("steps")
    if not isinstance(steps, list) or not steps or not all(map(identified, steps)):
        return "unclear"
    checks = [step for step in steps if not before_check(step)]
    failed = [step for step in steps if step.get("conclusion") in RED]
    if any(step in checks and step.get("status") == "completed" for step in failed):
        return "check"
    if not checks:
        proven = failed and all(INFRASTRUCTURE.fullmatch(step["name"]) for step in failed)
        return "infrastructure" if proven else "unclear"
    started = any(step.get("status") in ("in_progress", "completed") for step in checks)
    return "check" if job["conclusion"] == "timed_out" and started and not failed else "unclear"


def identified(step):
    return isinstance(step, dict) and isinstance(step.get("name"), str) and bool(step["name"].strip())


def current(job, run):
    attempt = job.get("run_attempt")
    return (isinstance(job.get("name"), str) and job.get("run_id") == run["id"] and job.get("head_sha") == run["head"]
            and job.get("status") == "completed" and type(attempt) is int
            and (attempt == run["attempt"] or attempt < run["attempt"] and job.get("conclusion") in PASSED))


def classify(run, jobs, metadata_check):
    """Only evidence from this exact attempt can prove what failed."""
    if run["conclusion"] not in RED or not all(current(job, run) for job in jobs):
        return "unclear"
    failed = [(job["name"] == metadata_check, failure_kind(job)) for job in jobs if job.get("conclusion") in RED]
    if (False, "check") in failed:
        return "check"
    if not failed or any(kind == "unclear" for _, kind in failed):
        return "unclear"
    if any(kind == "infrastructure" for _, kind in failed):
        return "infrastructure"
    return "metadata" if all(job.get("conclusion") in RED | PASSED for job in jobs) else "unclear"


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
