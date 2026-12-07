"""The first errors of every failed job for one commit, from runs, jobs, annotations and job logs."""

import re

from .state import APIError

PASSED = {"success", "neutral", "skipped"}
JOB_LIMIT = 10
LINE_LIMIT = 20
LINE_CHARS = 300
STAMP = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z ")


def commit_sha(raw):
    if not isinstance(raw, str) or not re.fullmatch(r"[0-9a-f]{7,40}", raw):
        raise APIError(400, "Expected a commit SHA of 7 to 40 lowercase hex digits")
    return raw


def ci_errors(poller, repo, sha):
    runs = poller.snapshot(repo)["runs"]
    rows = sorted((row for row in (runs["data"] or {}).values()
                   if isinstance(row, dict) and str(row.get("head_sha", "")).startswith(sha)),
                  key=lambda row: row.get("id") or 0)
    pending = sum(row.get("status") != "completed" for row in rows)
    failed = [row for row in rows if row.get("status") == "completed" and row.get("conclusion") not in PASSED]
    jobs = []
    for run in failed:
        sample = poller.jobs(repo, run["id"])
        if sample["data"] is None:
            unread = {"name": "jobs", "conclusion": run.get("conclusion"), "html_url": run.get("html_url")}
            jobs.append((run, unread, sample["error"] or "jobs unread"))
            continue
        jobs.extend((run, job, None) for job in sample["data"]
                    if job.get("status") == "completed" and job.get("conclusion") not in PASSED)
    report = []
    for run, job, problem in jobs[:JOB_LIMIT]:
        errors = []
        if problem is None:
            notes = poller.annotations(repo, job["id"])
            log = poller.job_errors(repo, job["id"], ranked=True)
            problem = notes["error"] if notes["data"] is None else log["error"] if log["data"] is None else None
            errors = first_lines(notes["data"] or [], log["data"] or [])
        report.append(entry(run, job, errors, problem))
    return {"sha": sha, "stale": runs["stale"], "pending": pending, "omitted": max(0, len(jobs) - JOB_LIMIT),
            "jobs": report}


def entry(run, job, errors, problem):
    return {"run_id": run.get("id"), "run": run.get("name"), "job_id": job.get("id"), "name": job.get("name"),
            "conclusion": job.get("conclusion"), "html_url": job.get("html_url"), "errors": errors,
            "error": problem}


def first_lines(annotations, log):
    """Failure annotations, then ##[error] lines, then test failures and other log matches, bounded."""
    lines, seen = [], set()
    for note in annotations:
        if not isinstance(note, dict) or note.get("annotation_level") != "failure":
            continue
        message = str(note.get("message") or "").strip()
        seen.add(message)
        title = f"{note['title']}: " if note.get("title") else ""
        where = f"{note.get('path')}:{note.get('start_line')}: " if note.get("path") else ""
        lines.append(f"{where}{title}{message}")
    for line in log:
        text = STAMP.sub("", line)
        if text.removeprefix("##[error]").strip() not in seen:
            lines.append(text)
    return [line[:LINE_CHARS] for line in lines[:LINE_LIMIT]]
