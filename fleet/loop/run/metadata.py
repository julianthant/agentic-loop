import hashlib
import json
import re

from fleet.config.project import load_project
from fleet.loop.escalation import timestamp

EDIT_RUN_DEADLINE_SECONDS = 600
EVENTS = ("pull_request", "pull_request_target")
MISSING_EDIT_RUN = "no PR metadata run for the edited title and body appeared on the landing head within 10 minutes"


def configuration(project):
    return load_project(project.root) if (project.root / "fleet.toml").is_file() else {}


def run_id(row):
    found = re.search(r"/actions/runs/([0-9]+)/", row.get("link") or "")
    return int(found[1]) if found else None


def revision(title, body):
    return hashlib.sha256(json.dumps([title, body]).encode()).hexdigest()


def receipt(number, written_at, head, title, body):
    return json.dumps({"number": number, "at": timestamp(written_at), "write_head": head,
                       "revision": revision(title, body)})


def written_at(saved, pull):
    saved = json.loads(saved) if saved else {}
    if saved.get("number") != pull["number"]:
        saved = {}
    if saved.get("revision") == revision(pull["title"], pull["body"]):
        return saved["at"]
    edited = timestamp(pull.get("lastEditedAt"))
    return edited if edited > saved.get("at", 0) else 0


def edit_run(run, number, head, edited):
    return (run.get("event") in EVENTS and run.get("head_sha") == head
            and any(item.get("number") == number for item in run.get("pull_requests") or [])
            and timestamp(run.get("created_at")) > edited)


def gate(loop, state, pull, runs, checks, name):
    edited = written_at(state.landing_write, pull)
    if not edited:
        return ("the PR metadata changed after Fleet recorded it" if state.landing_write
                else "GitHub did not supply a timestamp for the landing PR metadata")
    rows = {run_id(row): row["bucket"] for row in checks if row["name"] == name}
    waiting = False
    for run in sorted(runs, key=lambda run: (timestamp(run.get("created_at")), run["id"]), reverse=True):
        if not edit_run(run, pull["number"], state.head_sha, edited):
            continue
        if bucket := rows.get(run["id"]):
            if bucket == "pass":
                return None
            if bucket in ("fail", "cancel"):
                return "PR metadata ended unsuccessfully on the landing head after the PR edit"
            return ""
        if run.get("status") != "completed":
            waiting = True
            continue
        jobs = loop.tracking.jobs(state.repository, run["id"])
        matching = [job for job in jobs if job.get("name") == name]
        if matching:
            if any(job.get("status") != "completed" for job in matching):
                return ""
            if all(job.get("conclusion") == "success" for job in matching):
                return None
            return "PR metadata ended unsuccessfully on the landing head after the PR edit"
        waiting |= not jobs
    if not waiting and loop.clock() - max(edited, state.updated_at) >= EDIT_RUN_DEADLINE_SECONDS:
        return MISSING_EDIT_RUN
    return ""
