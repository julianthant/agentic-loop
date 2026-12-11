import os
import re
import sys
from argparse import ArgumentTypeError
from urllib.parse import urlsplit

from fleet.cli import ci_reads
from fleet.cli.review import SHA
from fleet.cli.track import TrackingError, api, session_arguments
from fleet.github.client import GitHub, GitHubError
from fleet.github.tickets import task_branch_problem
from fleet.loop.escalation import RED, trusted
from fleet.loop.run.inputs import read_ticket
from fleet.orca.adapter import retry_id
from fleet.orca.custody import host_lock

ISSUE_REF = re.compile(r"(?:[\w.-]+/[\w.-]+)?#[1-9][0-9]*", re.ASCII)
SETUP_STEP = re.compile(
    r"Set up job|Complete job|Install lint tool|Run npm ci|"
    r"(?:Post )?Run actions/(?:checkout|setup-node|setup-python)@[\w./-]+"
)


def add_parser(verbs):
    ci = verbs.add_parser("ci", help="manage task CI")
    commands = ci.add_subparsers(dest="ci_command", required=True)
    rerun = commands.add_parser("rerun", help="rerun failed task CI jobs once for a pushed head")
    rerun.add_argument("commit", help="full SHA of this ticket's pushed head")
    rerun.add_argument("--reason", required=True, type=reason_ref, help="issue reference or outage URL")
    session_arguments(rerun, ("repo", "issue"))
    rerun.set_defaults(run_ci=run)
    ci_reads.add_commands(commands)


def reason_ref(value):
    if len(value) <= 1024 and all(char.isprintable() and not char.isspace() for char in value):
        if ISSUE_REF.fullmatch(value):
            return value
        try:
            url = urlsplit(value)
            if url.scheme in {"https", "http"} and url.hostname and url.username is None:
                return value
        except ValueError:
            pass
    raise ArgumentTypeError("expected an issue reference (#123 or owner/repo#123) or an HTTP(S) URL")


def run(args):
    owner = {"dispatch": os.environ.get("FLEET_DISPATCH_ID"), "terminal": os.environ.get("ORCA_TERMINAL_HANDLE")}
    try:
        if not all(owner.values()):
            raise TrackingError("FLEET_DISPATCH_ID and ORCA_TERMINAL_HANDLE must name this session")
        if not SHA.fullmatch(args.commit):
            raise TrackingError("commit must be a full 40-character SHA")
        with host_lock(f"ci-rerun-{retry_id(f'{args.repo.casefold()}:{args.commit}')}"):
            audit, run_id = rerun(args, owner, GitHub())
    except (TrackingError, GitHubError, OSError) as error:
        print(f"fleet ci rerun: {error}", file=sys.stderr)
        return 1
    print(f"Requested rerun of failed jobs for run {run_id}. Reason logged at {audit}")
    return 0


def rerun(args, owner, github):
    repo, number, commit = args.repo, args.issue, args.commit
    project = next((row for row in api("projects") if row["repository"] == repo), None)
    if project is None or project.get("allow_ci_rerun") is not True:
        raise TrackingError(f"CI reruns are disabled or unavailable for {repo}")
    sample = api("issues", repo=repo, number=number)
    if sample.get("stale") or not isinstance(sample.get("data"), dict):
        raise TrackingError("tracking has no fresh issue data")
    issue = sample["data"]
    ticket, info = read_ticket(issue)
    leases = issue.get("leases") or []
    if not ticket.open or not any(row["role"] == "coder" and
                                  all(row["session"].get(key) == value for key, value in owner.items())
                                  for row in leases):
        raise TrackingError(f"this session does not hold the coder lease for open ticket #{number}")

    marker = f"CI rerun reserved: {commit}"
    if any(comment["body"].splitlines()[0] == marker for comment in trusted(issue.get("comments") or [])):
        raise TrackingError(f"{commit} already has a logged CI rerun")
    if task_branch_problem(info.branch) or github.branch_head(repo, info.branch) != commit:
        raise TrackingError(f"{commit} is not the pushed task head of #{number}")

    workflow = project["task_ci_workflow"]
    runs = github.workflow_runs(repo, workflow, commit)
    if any(row.get("run_attempt", 0) > 1 for row in runs):
        raise TrackingError(f"{commit} already had a CI rerun")
    latest = max((row for row in runs if row.get("head_sha") == commit and
                  row.get("head_branch") == info.branch and
                  (row.get("head_repository") or {}).get("full_name", "").casefold() == repo.casefold()),
                 key=lambda row: row["run_number"], default=None)
    if (not latest or latest.get("status") != "completed" or latest.get("conclusion") not in RED | {"cancelled"}
            or latest.get("run_attempt") != 1):
        raise TrackingError(f"{commit} has no completed failed first attempt of {workflow}")

    run_id = latest["id"]
    if latest["conclusion"] == "cancelled":
        if not cancelled_before_checks(repo, run_id, commit):
            raise TrackingError(f"run {run_id} was not cancelled before checks or its setup could not be verified")
        if github.branch_head(repo, info.branch) != commit:
            raise TrackingError(f"{commit} is not the pushed task head of #{number}")
    audit = github.comment(repo, number, f"{marker}\n\nRun: https://github.com/{repo}/actions/runs/{run_id}"
                           f"\n\nReason: {args.reason}")
    try:
        github.rerun_failed_jobs(repo, run_id)
    except GitHubError as error:
        raise TrackingError(f"{error}. The rerun is reserved at {audit} and cannot be requested again through Fleet") from error
    return audit, run_id


def cancelled_before_checks(repo, run_id, commit):
    sample = api("jobs", repo=repo, number=run_id)
    jobs = sample.get("data")
    if sample.get("stale") or sample.get("error") or not isinstance(jobs, list):
        return False
    if any(not isinstance(job, dict) or job.get("run_id") != run_id or job.get("run_attempt") != 1
           or job.get("head_sha") != commit or job.get("status") != "completed" for job in jobs):
        return False
    cancelled = [job.get("steps") for job in jobs if job.get("conclusion") == "cancelled"]
    return bool(cancelled) and all(isinstance(steps, list) and steps and all(before_check(step) for step in steps)
                                   for steps in cancelled)


def before_check(step):
    # shortcut: Actions exposes display names; use explicit step roles if workflows publish them.
    return isinstance(step, dict) and (
        step.get("conclusion") == "skipped"
        or (step.get("status") in ("pending", "queued") and not step.get("started_at") and not step.get("conclusion"))
        or (isinstance(step.get("name"), str) and SETUP_STEP.fullmatch(step["name"]) is not None)
    )
