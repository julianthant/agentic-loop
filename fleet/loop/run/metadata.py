import re

from fleet.config.project import load_project
from fleet.loop.escalation import timestamp

EDIT_RUN_DEADLINE_SECONDS = 600
ABSENT_ROW_SECONDS = 120
EVENTS = ("pull_request", "pull_request_target")


def configuration(project):
    return load_project(project.root) if (project.root / "fleet.toml").is_file() else {}


def run_id(row):
    found = re.search(r"/actions/runs/([0-9]+)/", row.get("link") or "")
    return int(found[1]) if found else None


def edit_run(run, pull, head):
    return bool(run) and (run.get("event") in EVENTS and run.get("head_sha") == head
                          and pull["number"] in [item.get("number") for item in run.get("pull_requests") or []]
                          and timestamp(run.get("created_at")) > timestamp(pull.get("lastEditedAt")))


def gate(loop, pull, head, runs, ids):
    edited = timestamp(pull.get("lastEditedAt"))
    if not edited or (ids and all(edit_run(runs.get(item), pull, head) for item in ids)):
        return None
    age = loop.clock() - edited
    if not ids and age >= ABSENT_ROW_SECONDS:
        return None
    if age >= EDIT_RUN_DEADLINE_SECONDS:
        return "no PR metadata run for the edited title and body appeared on the landing head within 10 minutes"
    return ""
