"""fleet ci: read the first errors of a commit's failed CI jobs and download a run's artifacts."""

import os
import sys
import zipfile
from pathlib import Path
from shutil import copyfileobj, rmtree
from tempfile import TemporaryFile, mkdtemp

from fleet.cli.track import TrackingError, api, call, tracking_request

ERRORS_TIMEOUT = 90
DOWNLOAD_TIMEOUT = 120
UNZIPPED_LIMIT = 2 * 1024 * 1024 * 1024


def add_parser(verbs):
    parser = verbs.add_parser("ci", help="read failed CI job errors and download run artifacts through tracking")
    parser.add_argument("--repo", default=os.environ.get("FLEET_REPO"), help="owner/name (default: FLEET_REPO)")
    actions = parser.add_subparsers(dest="action", required=True)
    errors = actions.add_parser("errors", help="print the first error lines of every failed job for a commit")
    errors.add_argument("sha")
    errors.add_argument("--from", dest="start", type=int, default=0, help="first failed job to show (default 0)")
    artifact = actions.add_parser("artifact", help="download a run's artifact and unzip it into a new folder")
    artifact.add_argument("run", type=int)
    artifact.add_argument("name")
    artifact.add_argument("--to", type=Path, required=True, help="folder to create (or an empty one)")
    parser.set_defaults(run_ci=run)


def run(args):
    if not args.repo:
        return fail("needs --repo or FLEET_REPO")
    try:
        return errors(args) if args.action == "errors" else artifact(args)
    except TrackingError as error:
        return fail(str(error))


def errors(args):
    query = {"repo": args.repo, "sha": args.sha} | ({"from": args.start} if args.start else {})
    report = api("ci-errors", timeout=ERRORS_TIMEOUT, **query)
    jobs, total = report["jobs"], report["total"]
    shown = f" (showing {args.start + 1} to {args.start + len(jobs)})" if jobs and len(jobs) < total else ""
    print(f"CI {args.sha[:7]}: " + (f"{total} failed job{'s' * (total != 1)}{shown}" if total else "no failed jobs"))
    for job in jobs:
        print(f"\n{job['run']} / {job['name']}: {job['conclusion']} (run {job['run_id']}, job {job['job_id']}) "
              f"{job['html_url']}")
        for line in job["errors"]:
            print(f"  {line}")
        if job["error"]:
            print(f"  (errors incomplete: {job['error']})")
    notes = list(report["incomplete"])
    if report["pending"]:
        notes.append(f"{report['pending']} run{'s' * (report['pending'] != 1)} still running")
    if report["next"] is not None:
        notes.append(f"more: fleet ci errors {args.sha} --from {report['next']}")
    for number, note in enumerate(notes):
        print(f"\n{note}" if number == 0 else note)
    return 0


def artifact(args):
    sample = api("artifacts", repo=args.repo, number=args.run, name=args.name)
    listed = sample["data"]
    if listed is None:
        return fail(f"could not list the artifacts of run {args.run}: {sample.get('error') or 'no read yet'}")
    found = [row for row in listed if row.get("name") == args.name and not row.get("expired")]
    if not found:
        names = ", ".join(sorted({row.get("name", "") for row in listed})) or "none"
        unread = f"; the list may be out of date: {sample['error']}" if sample.get("error") else ""
        return fail(f"no artifact named {args.name} on run {args.run} (have: {names}){unread}")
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
    """Extract into a fresh sibling folder and move it into place only once every member is written."""
    folder = folder.absolute()
    if folder.exists() and (not folder.is_dir() or any(folder.iterdir())):
        raise ValueError(f"{folder} already exists and is not an empty folder")
    folder.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(mkdtemp(prefix=".fleet-artifact-", dir=folder.parent)).resolve()
    try:
        with zipfile.ZipFile(file) as bundle:
            written = 0
            for member in bundle.infolist():
                target = (staging / member.filename).resolve()
                if target == staging or not target.is_relative_to(staging):
                    raise ValueError(f"unsafe path {member.filename}")
                if member.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                with bundle.open(member) as source, target.open("xb") as out:
                    while chunk := source.read(1024 * 1024):
                        written += len(chunk)
                        if written > UNZIPPED_LIMIT:
                            raise ValueError("artifact expands past 2 GiB")
                        out.write(chunk)
        if folder.exists():
            folder.rmdir()
        staging.rename(folder)
    except BaseException:
        rmtree(staging, ignore_errors=True)
        raise


def fail(message):
    print(f"fleet ci: {message}", file=sys.stderr)
    return 1
