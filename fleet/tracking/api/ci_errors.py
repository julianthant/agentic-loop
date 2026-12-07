"""The first errors of every failed job for one commit, from runs, jobs, annotations and job logs."""

import re
from time import monotonic

from .state import APIError

PASSED = {"success", "neutral", "skipped"}
JOB_LIMIT = 10
LINE_LIMIT = 20
LINE_CHARS = 300
BUDGET_SECONDS = 40
STAMP = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z ")


def commit_sha(raw):
    if not isinstance(raw, str) or not re.fullmatch(r"[0-9a-f]{7,40}", raw):
        raise APIError(400, "Expected a commit SHA of 7 to 40 lowercase hex digits")
    return raw


def start_index(raw):
    if raw is None:
        return 0
    if not re.fullmatch(r"0|[1-9][0-9]{0,5}", raw):
        raise APIError(400, "Expected from to be a job index")
    return int(raw)


def artifact_name(raw):
    if raw is not None and (not raw.strip() or len(raw) > 256 or any(ord(char) < 32 for char in raw)):
        raise APIError(400, "Expected an artifact name of 1 to 256 characters")
    return raw


def ci_errors(poller, repo, sha, start=0):
    deadline = monotonic() + BUDGET_SECONDS
    rows, incomplete = commit_runs(poller, repo, sha)
    pending = sum(row.get("status") != "completed" for row in rows)
    jobs = []
    for run in rows:
        if run.get("status") != "completed" or run.get("conclusion") in PASSED:
            continue
        sample = poller.jobs(repo, run["id"])
        if sample["error"]:
            kept = "; showing the last list read" if sample["data"] is not None else ""
            incomplete.append(f"jobs of run {run['id']} unread: {sample['error']}{kept}")
        jobs.extend((run, job) for job in sample["data"] or []
                    if job.get("status") == "completed" and job.get("conclusion") not in PASSED)
    report, index = [], start
    for run, job in jobs[start:start + JOB_LIMIT]:
        if report and monotonic() >= deadline:
            break
        notes = poller.annotations(repo, job["id"])
        log = poller.job_errors(repo, job["id"], ranked=True)
        problems = [f"{name}: {sample['error']}" for name, sample in (("annotations", notes), ("log", log))
                    if sample["error"]]
        report.append(entry(run, job, first_lines(notes["data"] or [], log["data"] or []), "; ".join(problems) or None))
        index += 1
    return {"sha": sha, "pending": pending, "total": len(jobs), "next": index if index < len(jobs) else None,
            "incomplete": incomplete, "jobs": report}


def commit_runs(poller, repo, sha):
    if len(sha) == 40:
        sample = poller.commit_runs(repo, sha)
    else:
        sample = poller.snapshot(repo)["runs"]
    incomplete = []
    if sample["error"] or sample["data"] is None:
        incomplete.append(f"run list unread: {sample['error'] or 'no read yet'}")
    elif len(sha) < 40 and sample["stale"]:
        incomplete.append("run list is stale")
    rows = sorted((row for row in (sample["data"] or {}).values()
                   if isinstance(row, dict) and str(row.get("head_sha", "")).startswith(sha)),
                  key=lambda row: row.get("id") or 0)
    if not rows and len(sha) < 40:
        incomplete.append("no run for this short SHA among the recent runs; pass the full SHA")
    return rows, incomplete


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
