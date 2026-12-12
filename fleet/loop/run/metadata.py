import hashlib
import json
import re

from fleet.config.project import load_project
from fleet.loop.escalation import RED, timestamp
from fleet.loop.run import rounds
from fleet.loop.run.inputs import TrackingError, failed_run_jobs

EDIT_RUN_DEADLINE_SECONDS = 600
EVENTS = ("pull_request", "pull_request_target")
MISSING_EDIT_RUN = "no PR metadata run for the edited title and body appeared on the landing head within 10 minutes"


def configuration(project):
    return load_project(project.root) if (project.root / "fleet.toml").is_file() else {}


def run_id(row):
    found = re.search(r"/actions/runs/([0-9]+)/", row.get("link") or "")
    return int(found[1]) if found else None


def parse_body(issue, contents):
    contents = contents.replace("\r\n", "\n").replace("\r", "\n")
    first, _, rest = contents.strip().partition("\n")
    title = first.removeprefix("Title: ").strip()
    if first.startswith("Title: ") and title:
        return with_closing(issue, title, rest.strip())


def with_closing(issue, title, body):
    closing = f"Closes #{issue}"
    if not re.search(rf"(?m)^{closing}[ \t]*\r?$", body):
        body = f"{closing}\n\n{body}".rstrip()
    return title, body


def revision(title, body):
    return hashlib.sha256(json.dumps([title, body]).encode()).hexdigest()


def receipt(number, written_at, head, title, body):
    return json.dumps({"number": number, "at": written_at, "write_head": head,
                       "revision": revision(title, body)})


def recorded(saved, pull):
    saved = json.loads(saved) if saved else {}
    return saved if saved.get("number") == pull["number"] else {}


def revision_at(pull):
    title_edit = next(iter((pull.get("titleEdits") or {}).get("nodes") or []), None)
    return max(timestamp(pull.get("createdAt")), timestamp(pull.get("lastEditedAt")),
               timestamp((title_edit or {}).get("createdAt")))


def edit_history(pull):
    edits = pull.get("userContentEdits") or {}
    count = edits.get("totalCount")
    body = next(iter(edits.get("nodes") or []), None)
    titles = (pull.get("titleEdits") or {}).get("nodes")
    if (not body or not body.get("id") or not count or not timestamp(pull.get("lastEditedAt"))
            or titles is None or titles and not (titles[0] or {}).get("id")):
        return None
    return [count, body["id"], pull["lastEditedAt"], titles[0]["id"] if titles else None]


def confirmed_revision(pull, saved):
    return (bool(saved.get("edit_history")) and edit_history(pull) == saved["edit_history"]
            and revision(pull["title"], pull["body"]) == saved["prepared_revision"])


def written_at(saved, pull):
    saved = recorded(saved, pull)
    edited = revision_at(pull)
    if saved.get("revision") == revision(pull["title"], pull["body"]):
        return max(saved["at"], edited)
    return edited if edited > saved.get("at", 0) else 0


def edit_run(run, number, head, edited):
    return (run.get("event") in EVENTS and run.get("head_sha") == head
            and any(item.get("number") == number for item in run.get("pull_requests") or [])
            and (edited is None or timestamp(run.get("created_at")) >= edited))


def attempt_jobs(tracking, repo, run):
    attempt = run.get("run_attempt")
    return [job for job in tracking.jobs(repo, run["id"])
            if job.get("run_id", run["id"]) == run["id"] and job.get("run_attempt", 1) == attempt]


def gate(loop, state, pull, runs, checks, name):
    corrected = correction(state)
    edited = None if corrected else written_at(state.landing_write, pull)
    if not corrected and not edited:
        return "the PR metadata changed after Fleet recorded it"
    rows = {run_id(row): row["bucket"] for row in checks if row["name"] == name}
    waiting = False
    for run in sorted(runs, key=lambda run: (timestamp(run.get("created_at")), run["id"]), reverse=True):
        if not edit_run(run, pull["number"], state.head_sha, edited):
            continue
        bucket = rows.get(run["id"])
        if run.get("status") != "completed":
            if bucket:
                return ""
            waiting = True
            continue
        if bucket and run.get("run_attempt") == 1:
            if bucket == "pass":
                return None
            if bucket == "fail":
                return run
            if bucket == "cancel":
                return "PR metadata ended unsuccessfully on the landing head after the PR edit"
            return ""
        jobs = attempt_jobs(loop.tracking, state.repository, run)
        matching = [job for job in jobs if job.get("name") == name]
        if bucket and not matching:
            return ""
        if matching:
            if any(job.get("status") != "completed" for job in matching):
                return ""
            if all(job.get("conclusion") == "success" for job in matching):
                return None
            if any(job.get("conclusion") in RED for job in matching):
                return run
            return "PR metadata ended unsuccessfully on the landing head after the PR edit"
        waiting |= not jobs
    if not waiting and loop.clock() - max(edited or 0, state.updated_at) >= EDIT_RUN_DEADLINE_SECONDS:
        return MISSING_EDIT_RUN
    return ""


def correction(state):
    failure = json.loads(state.failure or "{}")
    return failure if failure.get("prepared_revision") else {}


def correction_matches(state, pull, observed, desired):
    saved = correction(state)
    return not saved or (pull and pull["number"] in saved["pulls"] and pull["baseRefName"] == saved["base"]
                         and pull["headRefOid"] == observed and pull["headRefName"] == state.branch
                         and (observed == state.head_sha or (observed == state.reviewed_sha
                              and state.head_sha != saved.get("empty_head")))
                         and (pull["title"], pull["body"]) == desired and confirmed_revision(pull, saved))


def check_correction(store, state, git):
    saved = correction(state)
    if not saved:
        return False
    head, parent = state.head_sha, saved["head"]
    if (git.worktree_head() != head or git.checked("show", "-s", "--format=%P", head) != parent
            or git.checked("rev-parse", f"{head}^{{tree}}") != git.checked("rev-parse", f"{parent}^{{tree}}")):
        store.settle_landing(state, "ci_pending")
    else:
        store.settle_landing(state, "landing", failure=json.dumps(saved | {"empty_head": head}))
    return True


def carried_run(state):
    saved = correction(state)
    if saved.get("empty_head") == state.head_sha:
        return saved.get("green_run")


def only_metadata_failed(jobs):
    failed = [job for job in jobs if job.get("conclusion") not in ("success", "neutral", "skipped")]
    return bool(failed) and all(job.get("name") == rounds.METADATA_CHECK
                                and job.get("conclusion") in RED | {"cancelled"} for job in failed)


def current_failure_details(loop, state, pulls, pull, runs, run):
    name = rounds.METADATA_CHECK
    repo = state.repository
    workflow = loop.tracking.task_workflow(repo)
    task = (rounds.latest_run(runs, state, workflow) or {}).copy()
    selected = run.copy()
    errors = failure_details(loop.tracking, state, run, name)
    fresh = loop.tracking.commit_runs(repo, state.head_sha).values()
    if (rounds.latest_run(fresh, state, workflow) or {}) != task:
        return None
    if task.get("conclusion") in RED | {"cancelled"}:
        jobs = attempt_jobs(loop.tracking, repo, task)
        if any(job.get("status") != "completed" for job in jobs) or not only_metadata_failed(jobs):
            return None
    pending, checks = pulls.required_checks(pull)
    if pending or any(row["bucket"] in ("fail", "cancel") and row["name"] != name for row in checks):
        return None
    current = pulls.find()
    if (not current or any(current.get(key) != pull.get(key) for key in
                           ("number", "headRefOid", "baseRefName", "title", "body", "autoMergeRequest"))
            or revision_at(current) != revision_at(pull) or edit_history(current) != edit_history(pull)):
        return None
    if gate(loop, state, current, fresh, checks, name) == selected:
        return errors


def failure_details(tracking, state, run, name):
    lines = [run.get("html_url") or f"https://github.com/{state.repository}/actions/runs/{run['id']}"]
    incomplete = False
    try:
        for job in failed_run_jobs(tracking, state.repository, state.head_sha, run["id"]):
            if job["name"] == name:
                lines.extend(job["errors"])
                incomplete |= bool(job.get("error")) or not job["errors"]
    except TrackingError:
        incomplete = True
    if incomplete or len(lines) == 1:
        lines.append(f"{name} error lines unavailable or incomplete.")
    return "\n".join(lines)
