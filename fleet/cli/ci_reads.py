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


def add_commands(commands):
    errors = commands.add_parser("errors", help="print the first error lines of every failed job for a commit")
    errors.add_argument("sha")
    errors.add_argument("--after", help="continue after this run:job cursor from an earlier reply")
    artifact = commands.add_parser("artifact", help="download a run's artifact and unzip it into a new folder")
    artifact.add_argument("run", type=int)
    artifact.add_argument("name")
    artifact.add_argument("--to", type=Path, required=True, help="new folder to create")
    for command, action in ((errors, show_errors), (artifact, fetch_artifact)):
        command.add_argument("--repo", default=os.environ.get("FLEET_REPO"), help="owner/name (default: FLEET_REPO)")
        command.set_defaults(run_ci=lambda args, action=action: run(args, action))


def run(args, action):
    if not args.repo:
        return fail("needs --repo or FLEET_REPO")
    try:
        return action(args)
    except TrackingError as error:
        return fail(str(error))


def show_errors(args):
    query = {"repo": args.repo, "sha": args.sha} | ({"after": args.after} if args.after else {})
    report = api("ci-errors", timeout=ERRORS_TIMEOUT, **query)
    jobs = report["jobs"]
    count = f"{len(jobs)} failed job{'s' * (len(jobs) != 1)}" if jobs else "no failed jobs"
    print(f"CI {args.sha[:7]}: {count}{' after ' + args.after if args.after else ''}")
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
        notes.append(f"more: fleet ci errors {args.sha} --after {report['next']}")
    for number, note in enumerate(notes):
        print(f"\n{note}" if number == 0 else note)
    return 0


def fetch_artifact(args):
    if args.to.exists():
        return fail(f"{args.to} already exists; name a new folder")
    sample = api("artifacts", repo=args.repo, number=args.run, name=args.name)
    if sample["data"] is None:
        return fail(f"could not list the artifacts of run {args.run}: {sample.get('error') or 'no read yet'}")
    warnings = [f"the artifact list could not be refreshed and is from an earlier read: {sample['error']}"
                if sample.get("error") else "",
                "the run has more than the 1,000 artifacts read" if sample["data"]["truncated"] else ""]
    for warning in filter(None, warnings):
        print(f"fleet ci: warning: {warning}", file=sys.stderr)
    named = [row for row in sample["data"]["artifacts"] if row.get("name") == args.name]
    found = [row for row in named if not row.get("expired")]
    if not found:
        state = f"only expired ones ({len(named)})" if named else "none"
        return fail(f"no unexpired artifact named {args.name} on run {args.run}: {state}")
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
    folder = folder.absolute()
    if folder.exists():
        raise ValueError(f"{folder} already exists")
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
            raise ValueError(f"{folder} appeared while unzipping")
        staging.rename(folder)
    except BaseException:
        rmtree(staging, ignore_errors=True)
        raise


def fail(message):
    print(f"fleet ci: {message}", file=sys.stderr)
    return 1
