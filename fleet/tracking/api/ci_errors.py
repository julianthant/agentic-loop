import json
import re
from base64 import urlsafe_b64decode, urlsafe_b64encode
from binascii import Error as Base64Error
from time import monotonic

from fleet.tracking.poller.deadline import Deadline

from .state import APIError

PASSED = {"success", "neutral", "skipped"}
JOB_LIMIT = 10
LINE_LIMIT = 20
LINE_CHARS = 300
BUDGET_SECONDS = 40
RESERVE_SECONDS = 5
ARTIFACTS_BUDGET_SECONDS = 8
ARTIFACT_BUDGET_SECONDS = 100
STAMP = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z ")
FULL_SHA = re.compile(r"[0-9a-f]{40}")


def commit_sha(raw):
    if not isinstance(raw, str) or not re.fullmatch(r"[0-9a-f]{7,40}", raw):
        raise APIError(400, "Expected a commit SHA of 7 to 40 lowercase hex digits")
    return raw


def cursor(raw):
    if raw is None:
        return None
    try:
        if len(raw) > 65536 or not re.fullmatch(r"[A-Za-z0-9_-]+", raw):
            raise ValueError
        state = json.loads(urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))
        if not (isinstance(state, dict) and state.keys() == {"sha", "done", "at"}
                and isinstance(state["sha"], str) and FULL_SHA.fullmatch(state["sha"])
                and isinstance(state["done"], list) and all(ids(pair, 2) for pair in state["done"])
                and isinstance(state["at"], list) and all(ids(spot, 3) for spot in state["at"])):
            raise ValueError
    except (ValueError, UnicodeError, Base64Error):
        raise APIError(400, "Expected cursor to be the next value of an earlier reply") from None
    return state


def ids(value, length):
    return isinstance(value, list) and len(value) == length and all(
        type(item) is int and 0 < item < 2 ** 63 for item in value)


def encode(state):
    return urlsafe_b64encode(json.dumps(state, separators=(",", ":")).encode()).decode().rstrip("=")


def artifact_name(raw):
    if raw is not None and (not raw.strip() or len(raw) > 256 or any(ord(char) < 32 for char in raw)):
        raise APIError(400, "Expected an artifact name of 1 to 256 characters")
    return raw


def ci_errors(poller, repo, sha, resume=None, clock=monotonic):
    deadline = Deadline(BUDGET_SECONDS, RESERVE_SECONDS, clock)
    if resume is not None and not resume["sha"].startswith(sha):
        raise APIError(400, "The cursor belongs to another commit")
    full, incomplete = (resume["sha"], []) if resume else full_sha(poller, repo, sha, deadline)
    if full is None:
        return {"sha": sha, "pending": 0, "next": None, "incomplete": incomplete, "jobs": []}
    done = {tuple(pair) for pair in resume["done"]} if resume else set()
    at = {(run_id, attempt): job_id for run_id, attempt, job_id in resume["at"]} if resume else {}
    runs = poller.commit_runs(repo, full, deadline, resume=resume is not None)
    if runs["error"]:
        kept = "; using the last list read" if runs["data"] is not None else ""
        incomplete.append(f"run list unread: {runs['error']}{kept}")
    rows = sorted((row for row in (runs["data"] or {}).values() if isinstance(row, dict)),
                  key=lambda row: row.get("id") or 0)
    pending = sum(row.get("status") != "completed" for row in rows)
    report, stop, retry = [], None, bool(runs["error"]) or runs["data"] is None
    for run in rows:
        if run.get("status") != "completed" or run.get("conclusion") in PASSED:
            continue
        if (run["id"], run.get("run_attempt")) in done:
            continue
        if deadline.expired:
            stop = "the time budget ran out"
            break
        sample = poller.attempt_jobs(repo, run["id"], run.get("run_attempt"), deadline)
        if sample["error"] or sample["data"] is None:
            if deadline.expired:
                stop = "the time budget ran out"
                break
            incomplete.append(f"jobs of run {run['id']} unread: {sample['error']}")
            retry = True
            continue
        key = run["id"], sample["data"]["attempt"]
        if key[1] != run.get("run_attempt"):
            pending += 1
            continue
        skip = at.get(key, 0)
        failed = sorted((job for job in sample["data"]["jobs"] if job.get("status") == "completed"
                         and job.get("conclusion") not in PASSED and job["id"] > skip), key=lambda job: job["id"])
        for job in failed:
            stop = "the reply holds its 10 jobs" if len(report) == JOB_LIMIT else job_stop(deadline)
            notes = None if stop else poller.annotations(repo, job["id"], deadline)
            if notes and notes["error"] and deadline.expired:
                stop = "the time budget ran out"
            log = None if stop else poller.job_errors(repo, job["id"], ranked=True, deadline=deadline)
            if log and log["data"] is None and deadline.expired:
                stop = "the time budget ran out"
            if stop:
                break
            report.append(entry(run, job, notes, log))
            at[key] = job["id"]
        if stop:
            break
        done.add(key)
        at.pop(key, None)
    incomplete += [f"job {job['job_id']}: {job['error']}" for job in report if job["error"]]
    if stop:
        incomplete.append(f"{stop} before every failed job was read; continue with next")
    more = stop is not None or retry
    return {"sha": full, "pending": pending, "incomplete": incomplete, "jobs": report,
            "next": encode({"sha": full, "done": sorted(done), "at": [[*key, job_id] for key, job_id in sorted(at.items())]})
            if more else None}


def job_stop(deadline):
    return "the time budget ran out" if deadline.expired else None


def full_sha(poller, repo, sha, deadline):
    if len(sha) == 40:
        return sha, []
    recent = {row.get("head_sha") for row in (poller.snapshot(repo)["runs"]["data"] or {}).values()
              if isinstance(row, dict) and str(row.get("head_sha", "")).startswith(sha)}
    if len(recent) == 1 and FULL_SHA.fullmatch(str(*recent)):
        return recent.pop(), []
    sample = poller.commit(repo, sha, deadline)
    if sample["data"]:
        return sample["data"], []
    return None, [f"commit {sha} unread: {sample['error']}; run the command again" if sample["error"]
                  else f"no commit {sha} in the repository"]


def entry(run, job, notes, log):
    problems = [f"{name}: {sample['error']}" for name, sample in (("annotations", notes), ("log", log))
                if sample["error"]]
    found = notes["data"] or {"failures": [], "page": 1}
    if found["page"] is not None:
        problems.append(f"annotations: read stopped before page {found['page']}")
    lines = log["data"] or {"lines": [], "stopped": None}
    if lines["stopped"]:
        problems.append(f"log: {lines['stopped']}")
    return {"run_id": run.get("id"), "run": run.get("name"), "job_id": job.get("id"), "name": job.get("name"),
            "conclusion": job.get("conclusion"), "html_url": job.get("html_url"),
            "errors": first_lines(found["failures"], lines["lines"]), "error": "; ".join(problems) or None}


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
