"""fleet ci: read the first errors of a commit's failed CI jobs and download a run's artifacts."""

import os
import sys
import zipfile
from pathlib import Path
from shutil import copyfileobj
from tempfile import TemporaryFile

from fleet.cli.track import TrackingError, api, call, tracking_request

DOWNLOAD_TIMEOUT = 120


def add_parser(verbs):
    parser = verbs.add_parser("ci", help="read failed CI job errors and download run artifacts through tracking")
    parser.add_argument("--repo", default=os.environ.get("FLEET_REPO"), help="owner/name (default: FLEET_REPO)")
    actions = parser.add_subparsers(dest="action", required=True)
    errors = actions.add_parser("errors", help="print the first error lines of every failed job for a commit")
    errors.add_argument("sha")
    artifact = actions.add_parser("artifact", help="download a run's artifact and unzip it into a folder")
    artifact.add_argument("run", type=int)
    artifact.add_argument("name")
    artifact.add_argument("--to", type=Path, required=True, help="folder to unzip into")
    parser.set_defaults(run_ci=run)


def run(args):
    if not args.repo:
        return fail("needs --repo or FLEET_REPO")
    try:
        return errors(args) if args.action == "errors" else artifact(args)
    except TrackingError as error:
        return fail(str(error))


def errors(args):
    report = api("ci-errors", repo=args.repo, sha=args.sha)
    jobs = report["jobs"]
    head = f"CI {args.sha[:7]}: "
    print(head + (f"{len(jobs) + report['omitted']} failed job{'s' * (len(jobs) + report['omitted'] != 1)}"
                  if jobs else "no failed jobs"))
    for job in jobs:
        print(f"\n{job['run']} / {job['name']}: {job['conclusion']} (run {job['run_id']}, job {job['job_id']}) "
              f"{job['html_url']}")
        for line in job["errors"]:
            print(f"  {line}")
        if job["error"]:
            print(f"  (errors unread: {job['error']})")
    notes = []
    if report["pending"]:
        notes.append(f"{report['pending']} run{'s' * (report['pending'] != 1)} still running")
    if report["omitted"]:
        notes.append(f"{report['omitted']} more failed jobs not shown")
    if report.get("stale"):
        notes.append("the run list is stale")
    if notes:
        print("\n" + "; ".join(notes))
    return 0


def artifact(args):
    listed = api("artifacts", repo=args.repo, number=args.run)["data"] or []
    found = [row for row in listed if row.get("name") == args.name and not row.get("expired")]
    if not found:
        names = ", ".join(sorted({row.get("name", "") for row in listed})) or "none"
        return fail(f"no artifact named {args.name} on run {args.run} (have: {names})")
    with TemporaryFile() as zipped:
        download("artifact", zipped, repo=args.repo, number=found[-1]["id"])
        zipped.seek(0)
        try:
            unzip(zipped, args.to)
        except (zipfile.BadZipFile, ValueError, OSError) as error:
            return fail(f"could not unzip {args.name}: {error}")
    print(args.to)
    return 0


def download(route, target, **query):
    call(route, tracking_request(route, **query), lambda response: copyfileobj(response, target), DOWNLOAD_TIMEOUT)


def unzip(file, folder):
    root = folder.resolve()
    with zipfile.ZipFile(file) as bundle:
        members = bundle.infolist()
        for member in members:
            if not (root / member.filename).resolve().is_relative_to(root):
                raise ValueError(f"unsafe path {member.filename}")
        root.mkdir(parents=True, exist_ok=True)
        bundle.extractall(root)


def fail(message):
    print(f"fleet ci: {message}", file=sys.stderr)
    return 1
