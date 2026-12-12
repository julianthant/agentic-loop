import json
import re

from fleet.config.project import load_project
from fleet.loop.escalation import RED
from fleet.loop.run import rounds
from fleet.loop.run.inputs import TrackingError, failed_run_jobs


def configuration(project):
    return load_project(project.root) if (project.root / "fleet.toml").is_file() else {}


def run_id(row):
    found = re.search(r"/actions/runs/([0-9]+)(?:/|$)", row.get("link") or "")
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


def pending(head, runs, rows):
    ids = {run_id(row) for row in rows}
    if any(run["id"] in ids and run.get("head_sha") != head for run in runs):
        return True
    workflows = {row["workflow"] for row in rows if row.get("workflow")}
    workflows.add(rounds.METADATA_CHECK)
    paths = {run["path"] for run in runs if run["id"] in ids and run.get("path")}
    return any(run.get("head_sha") == head and run.get("status") in ("queued", "in_progress")
               and (run["id"] in ids or run.get("name") in workflows or run.get("path") in paths)
               for run in runs)


def correction(state):
    failure = json.loads(state.failure or "{}")
    return failure if failure.get("prepared") else {}


def correction_matches(state, pull, observed, desired):
    saved = correction(state)
    return not saved or (pull and pull["number"] in saved["pulls"] and pull["baseRefName"] == saved["base"]
                         and pull["headRefOid"] == observed and pull["headRefName"] == state.branch
                         and (observed == state.head_sha or (observed == state.reviewed_sha
                              and state.head_sha != saved.get("empty_head")))
                         and (pull["title"], pull["body"]) == desired)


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


def carried_ci(state):
    saved = correction(state)
    return saved.get("empty_head") == state.head_sha and saved.get("green_ci", False)


def only_metadata_failed(jobs):
    failed = [job for job in jobs if job.get("conclusion") not in ("success", "neutral", "skipped")]
    return bool(failed) and all(job.get("name") == rounds.METADATA_CHECK
                                and job.get("conclusion") in RED | {"cancelled"} for job in failed)


def failure_details(tracking, state, row, runs):
    name = rounds.METADATA_CHECK
    identifier = run_id(row)
    if not identifier:
        return f"{row.get('link') or name}\n{name} error lines unavailable or incomplete."
    run = next((run for run in runs if run["id"] == identifier), {})
    lines = [run.get("html_url") or f"https://github.com/{state.repository}/actions/runs/{identifier}"]
    incomplete = False
    try:
        for job in failed_run_jobs(tracking, state.repository, state.head_sha, identifier):
            if job["name"] == name:
                lines.extend(job["errors"])
                incomplete |= bool(job.get("error")) or not job["errors"]
    except TrackingError:
        incomplete = True
    if incomplete or len(lines) == 1:
        lines.append(f"{name} error lines unavailable or incomplete.")
    return "\n".join(lines)
