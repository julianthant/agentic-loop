import re
from collections import Counter
from pathlib import Path

from fleet.loop.decide.batch_run import label, select_run
from fleet.loop.decide.ci_steps import before_check
from fleet.loop.escalation import RED

INFRASTRUCTURE = re.compile(r"Set up job|Run actions/(?:checkout|setup-node|setup-python)@[\w./-]+")
JOB_LINK = re.compile(r"/actions/runs/[0-9]+/job/([0-9]+)(?:[/?#]|$)")
PASSED = frozenset({"success", "neutral", "skipped"})


def failure_kind(job):
    steps = job.get("steps")
    if not isinstance(steps, list) or not steps or not all(map(identified, steps)):
        return "unclear"
    checks = [step for step in steps if not before_check(step)]
    failed = [step for step in steps if step.get("conclusion") in RED]
    if any(step.get("status") != "completed" for step in failed):
        return "unclear"
    if any(step in checks for step in failed):
        return "check"
    if not checks:
        proven = failed and all(INFRASTRUCTURE.fullmatch(step["name"]) for step in failed)
        return "infrastructure" if proven else "unclear"
    started = any(step.get("status") in ("in_progress", "completed") for step in checks)
    return "check" if job["conclusion"] == "timed_out" and started and not failed else "unclear"


def identified(row):
    return isinstance(row, dict) and isinstance(row.get("name"), str) and bool(row["name"].strip())


def current(job, run):
    attempt = job.get("run_attempt")
    return (identified(job) and job.get("run_id") == run["id"] and job.get("head_sha") == run["head"]
            and job.get("status") == "completed" and job.get("conclusion") in RED | PASSED | {"cancelled"}
            and type(attempt) is int
            and (attempt == run["attempt"] or attempt < run["attempt"] and job.get("conclusion") in PASSED))


def classify(run, jobs, metadata_check):
    """Only evidence from this exact attempt can prove what failed."""
    if run["conclusion"] not in RED or not all(current(job, run) for job in jobs):
        return "unclear"
    failed = [(job["name"] == metadata_check, failure_kind(job)) for job in jobs if job.get("conclusion") in RED]
    if not failed or any(kind == "unclear" for _, kind in failed):
        return "unclear"
    if (False, "check") in failed:
        return "check"
    if (True, "check") in failed:
        return "metadata"
    return "infrastructure"


def red_runs(batch, base_branch, runs, rows):
    """Match every failed required row to its current red run. Return the rows without one."""
    found, unresolved = {}, []
    for row in rows:
        if row["bucket"] not in ("fail", "cancel"):
            continue
        run = runs.get(row["id"])
        latest = run and select_run(runs.values(), batch, base_branch, workflow=Path(run.get("path") or "").name)
        if latest and latest["id"] == run["id"] and latest["status"] == "completed" and latest["conclusion"] in RED:
            found[latest["id"]] = latest
        else:
            unresolved.append(row)
    return list(found.values()), unresolved


def superseded(runs, polled, head):
    """Report a repository poll that already shows a newer state than the commit read."""
    for row in polled:
        if row.get("head_sha") != head:
            continue
        run = runs.get(row["id"])
        if not run or (row.get("run_attempt") or 0) > (run.get("run_attempt") or 0):
            return True
        if (row.get("run_attempt") == run.get("run_attempt") and row.get("status") == "completed"
                and (row["status"], row.get("conclusion")) != (run.get("status"), run.get("conclusion"))):
            return True
    return False


def linked_job(row):
    found = JOB_LINK.search(row.get("link") or "")
    return int(found[1]) if found else None


def unproven(rows, jobs):
    """Each failed row needs the one current job its link names. A shared or repeated job proves neither row."""
    expected = {"fail": RED, "cancel": {"cancelled"}}
    failed = [row for row in rows if row["bucket"] in expected and row["id"] in jobs]
    links = Counter((row["id"], linked_job(row)) for row in failed)

    def proven(row):
        number = linked_job(row)
        matches = [job for job in jobs[row["id"]] if number is not None and job.get("id") == number]
        return (len(matches) == links[row["id"], number] == 1 and matches[0]["name"] == row["name"]
                and matches[0]["conclusion"] in expected[row["bucket"]])

    return [row for row in failed if not proven(row)]


def halves(members):
    middle = (len(members) + 1) // 2
    return members[:middle], members[middle:]


def red_notes(batch, member, jobs, reports):
    return "\n".join((f"Batch CI failed on {batch['built_head']}, which holds only {label(member)} at "
                      f"{member['head']} merged into {batch['base']}.", f"Failed jobs: {', '.join(jobs)}", *reports))
