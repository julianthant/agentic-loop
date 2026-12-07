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


def cursor(raw):
    match = re.fullmatch(r"(0|[1-9][0-9]{0,18}):(0|[1-9][0-9]{0,18})", raw or "")
    if raw is not None and not match:
        raise APIError(400, "Expected after to be a run:job cursor")
    return (int(match[1]), int(match[2])) if match else (0, 0)


def artifact_name(raw):
    if raw is not None and (not raw.strip() or len(raw) > 256 or any(ord(char) < 32 for char in raw)):
        raise APIError(400, "Expected an artifact name of 1 to 256 characters")
    return raw


def ci_errors(poller, repo, sha, after=(0, 0)):
    deadline = monotonic() + BUDGET_SECONDS
    rows, incomplete = commit_runs(poller, repo, sha, deadline)
    pending = sum(row.get("status") != "completed" for row in rows)
    report, last, done = [], after, True
    for run in rows:
        if run["id"] < after[0] or run.get("status") != "completed" or run.get("conclusion") in PASSED:
            continue
        if monotonic() >= deadline:
            done = False
            break
        sample = poller.jobs(repo, run["id"], deadline)
        if sample["error"]:
            kept = "; showing the last list read" if sample["data"] is not None else ""
            incomplete.append(f"jobs of run {run['id']} unread: {sample['error']}{kept}")
        failed = sorted((job for job in sample["data"] or []
                         if job.get("status") == "completed" and job.get("conclusion") not in PASSED
                         and (run["id"], job["id"]) > after), key=lambda job: job["id"])
        for job in failed:
            if len(report) == JOB_LIMIT or monotonic() >= deadline:
                done = False
                break
            notes = poller.annotations(repo, job["id"], deadline)
            log = poller.job_errors(repo, job["id"], ranked=True, deadline=deadline)
            report.append(entry(run, job, notes, log))
            last = run["id"], job["id"]
        if not done:
            break
    if not done and not report:
        incomplete.append("the time budget ran out before any job was read; continue to retry")
    return {"sha": sha, "pending": pending, "next": None if done else f"{last[0]}:{last[1]}",
            "incomplete": incomplete, "jobs": report}


def commit_runs(poller, repo, sha, deadline):
    if len(sha) == 40:
        sample = poller.commit_runs(repo, sha, deadline)
        if sample["data"] is not None:
            sample = sample | {"data": sample["data"]["runs"], "truncated": sample["data"]["truncated"]}
    else:
        sample = poller.snapshot(repo)["runs"]
    incomplete = []
    if sample["error"] or sample["data"] is None:
        incomplete.append(f"run list unread: {sample['error'] or 'no read yet'}")
    elif len(sha) < 40 and sample["stale"]:
        incomplete.append("run list is stale")
    if sample.get("truncated"):
        incomplete.append("the commit has more workflow runs than the 1,000 read")
    rows = sorted((row for row in (sample["data"] or {}).values()
                   if isinstance(row, dict) and str(row.get("head_sha", "")).startswith(sha)),
                  key=lambda row: row.get("id") or 0)
    if not rows and len(sha) < 40:
        incomplete.append("no run for this short SHA among the recent runs; pass the full SHA")
    return rows, incomplete


def entry(run, job, notes, log):
    problems = [f"{name}: {sample['error']}" for name, sample in (("annotations", notes), ("log", log))
                if sample["error"]]
    found = notes["data"] or {"failures": [], "truncated": False}
    if found["truncated"]:
        problems.append("annotations: more than 1,000 read without enough failures")
    return {"run_id": run.get("id"), "run": run.get("name"), "job_id": job.get("id"), "name": job.get("name"),
            "conclusion": job.get("conclusion"), "html_url": job.get("html_url"),
            "errors": first_lines(found["failures"], log["data"] or []), "error": "; ".join(problems) or None}


def first_lines(annotations, log):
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
        key = text.removeprefix("##[error]").strip()
        if key not in seen:
            seen.add(key)
            lines.append(text)
    return [line[:LINE_CHARS] for line in lines[:LINE_LIMIT]]
