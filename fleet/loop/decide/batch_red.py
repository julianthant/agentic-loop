import re
from collections import Counter
from pathlib import Path

from fleet.loop.decide.batch_run import label, select_run
from fleet.loop.decide.ci_steps import before_check
from fleet.loop.escalation import RED

INFRASTRUCTURE = re.compile(r"Set up job|Run actions/(?:checkout|setup-node|setup-python)@[\w./-]+")
JOB_LINK = re.compile(r"/actions/runs/[0-9]+/job/([0-9]+)(?:[/?#]|$)")
PASSED = frozenset({"success", "neutral", "skipped"})
PASSING = ("pass", "skipping")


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
    """Match every settled required row to its current run. Return the red runs behind failed rows, the other
    red runs behind passing rows, and the rows their run does not support."""
    failed, beside, unresolved = {}, {}, []
    for row in rows:
        passing = row["bucket"] in PASSING
        if passing and row["id"] is None:
            continue
        run = runs.get(row["id"])
        latest = run and select_run(runs.values(), batch, base_branch, workflow=Path(run.get("path") or "").name)
        if not latest or latest["id"] != run["id"] or latest["status"] != "completed":
            unresolved.append(row)
        elif latest["conclusion"] in RED:
            (beside if passing else failed)[latest["id"]] = latest
        elif not passing or latest["conclusion"] not in PASSED:
            unresolved.append(row)
    return list(failed.values()), [run for number, run in beside.items() if number not in failed], unresolved


def same_rows(before, after):
    def seen(rows):
        return Counter((row["name"], row["bucket"], row.get("link")) for row in rows)

    return seen(before) == seen(after)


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


def unproven(rows, jobs, samples):
    """Each row of a red run needs the one current job its link names. A shared or repeated job proves neither row."""
    expected = {"fail": RED, "cancel": {"cancelled"}} | dict.fromkeys(PASSING, PASSED)
    linked = [row for row in rows if row["bucket"] in expected and row["id"] in jobs]
    links = Counter((row["id"], linked_job(row)) for row in linked)
    runs = {sample["id"]: sample for sample in samples}

    def proven(row):
        number = linked_job(row)
        matches = [job for job in jobs[row["id"]] if number is not None and job.get("id") == number]
        return (len(matches) == links[row["id"], number] == 1 and current(matches[0], runs[row["id"]])
                and matches[0]["name"] == row["name"]
                and matches[0]["conclusion"] in expected[row["bucket"]])

    return [row for row in linked if not proven(row)]


def halves(members):
    middle = (len(members) + 1) // 2
    return members[:middle], members[middle:]


def red_notes(batch, member, jobs, reports):
    return "\n".join((f"Batch CI failed on {batch['built_head']}, which holds only {label(member)} at "
                      f"{member['head']} merged into {batch['base']}.", f"Failed jobs: {', '.join(jobs)}", *reports))
