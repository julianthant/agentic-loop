import json
import re
from dataclasses import replace

from fleet.config.project import ConfigError, load_project
from fleet.loop.decide.landing_mode import batch_settings
from fleet.loop.escalation import RED
from fleet.loop.run import rounds
from fleet.loop.run.inputs import TrackingError, failed_run_jobs

UNMATCHED = "fleet.toml does not load, or names another repository or base branch"


def configuration(project):
    saved = getattr(project, "landing", None)
    settings = saved["settings"] if saved else None
    if not (project.root / "fleet.toml").is_file():
        return dict(settings or {})
    return load_project(project.root, saved_batch=settings)


def configured(project):
    try:
        config = configuration(replace(project, landing=None))
    except (ConfigError, OSError, UnicodeError):
        return None
    live = config.get("repository"), config.get("base_branch")
    return batch_settings(config) if live == (project.repository, project.base_branch) else None


def may_cut(project):
    live, mode = configured(project), project.landing
    return live is not None and (mode["phase"] == "cutover" or live == mode["settings"])


def run_id(row):
    found = re.search(r"/actions/runs/([0-9]+)(?:/|$)", row.get("link") or "")
    return int(found[1]) if found else None


CLOSING = re.compile(r"\b(?:clos(?:e[sd]?|ing)|fix(?:e[sd]|ing)?|resolv(?:e[sd]?|ing))\b[:\s]+"
                     r"(?:[\w.-]+/[\w.-]+)?#\d+|\b(?:clos(?:e[sd]?|ing)|fix(?:e[sd]|ing)?|resolv(?:e[sd]?|ing))\b[:\s]+https?://", re.I)


def parse_body(issue, contents, plan=None):
    contents = contents.replace("\r\n", "\n").replace("\r", "\n")
    first, _, rest = contents.strip().partition("\n")
    title = first.removeprefix("Title: ").strip()
    if first.startswith("Title: ") and title:
        return with_closing(issue, title, rest.strip(), plan)


def with_closing(issue, title, body, plan=None):
    if plan:
        if issue != plan["issues"][0]:
            raise TrackingError("Only the ticket leader can prepare its pull request")
        permitted = {f"closes #{number}" for number in plan["issues"]}
        lines = [line for line in body.splitlines() if line.strip().lower() not in permitted
                 and line.strip().lower() != "## resolved issues"]
        prose = "\n".join(lines).strip()
        if CLOSING.search(prose) or CLOSING.search(plan["pr_title"]):
            raise TrackingError("Remove closing keywords outside the ticket's child closing lines")
        summary, resolved = plan["pr_body"].split("## Resolved Issues\n", 1)
        return plan["pr_title"], f"{prose or summary.strip()}\n\n## Resolved Issues\n{resolved}"

    closing = f"Closes #{issue}"
    if not re.search(rf"(?m)^{closing}[ \t]*\r?$", body):
        body = f"{closing}\n\n{body}".rstrip()
    return title, body


def matches_plan(issue, pull, plan):
    current = pull["title"], pull["body"]
    return current == with_closing(issue, *current, plan)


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
