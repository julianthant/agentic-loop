"""fleet verdict: the reviewer posts its verdict, tells its coder and ends its lease."""

import os
import sys
from pathlib import Path

from fleet.cli.review import trusted
from fleet.cli.track import TrackingError, api, session_arguments
from fleet.github.client import GitHub, GitHubError
from fleet.orca import Orca, OrcaError


def add_parser(verbs):
    parser = verbs.add_parser("verdict", help="post the review verdict, report it to the coder and end the lease")
    parser.add_argument("verdict", choices=("PUSH", "FIX", "DIAGNOSIS"))
    parser.add_argument("--body-file", type=Path, required=True, help="the findings, posted under the verdict line")
    session_arguments(parser, ("repo", "issue"))
    parser.set_defaults(run_verdict=run)


def run(args):
    owner = {"dispatch": os.environ.get("FLEET_DISPATCH_ID"), "terminal": os.environ.get("ORCA_TERMINAL_HANDLE")}
    if not all(owner.values()):
        return fail("FLEET_DISPATCH_ID and ORCA_TERMINAL_HANDLE must name this session")
    try:
        findings = args.body_file.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError) as error:
        return fail(f"cannot read {args.body_file}: {error}")
    if not findings:
        return fail(f"{args.body_file} is empty")
    try:
        return deliver(args.repo, args.issue, args.verdict, findings, owner)
    except (TrackingError, GitHubError, OrcaError) as error:
        return fail(str(error))


def deliver(repo, number, verdict, findings, owner):
    issue = api("issues", repo=repo, number=number)["data"]
    leases = {row["role"]: row for row in issue.get("leases") or []}
    mine = leases.get("reviewer")
    if mine is None:
        print(f"#{number} has no reviewer lease: its verdict was already delivered")
        return 0
    if {key: mine["session"][key] for key in owner} != owner:
        return fail(f"this session does not hold the reviewer lease for #{number}")
    if not mine["commit"]:
        return fail(f"the reviewer lease for #{number} names no commit")
    diagnosis = verdict == "DIAGNOSIS"
    if diagnosis != (mine["stage"] == "Diagnosing"):
        return fail(f"the reviewer lease for #{number} is at stage {mine['stage']}: it takes "
                    + ("only DIAGNOSIS" if mine["stage"] == "Diagnosing" else "PUSH or FIX"))
    # fleet review counts FIX verdicts since the last Ruling or Diagnosis, so this heading resets the count.
    heading = f"Diagnosis: {mine['commit']}" if diagnosis else f"REVIEW VERDICT: {verdict} {mine['commit']}"
    # The tier line is the review result fleet review counts FIX verdicts by.
    posted = next((c for c in trusted(issue.get("comments") or [])
                   if c["body"].splitlines()[0].strip() == heading), None)
    url = posted.get("html_url") if posted else GitHub().comment(repo, number, f"{heading}\nTier: {mine['session']['tier']}\n\n{findings}")
    if coder := leases.get("coder"):
        Orca(timeout=10).send_text(coder["session"]["terminal"], f"{heading} for #{number}: {url}"
                                                                 + (" Continue as the hard-tier coder from your progress file, with this diagnosis as your brief."
                                                                    if diagnosis else ""))
    # Deleting last keeps the row so a failed report is retried; a crash between the two repeats the report.
    api("leases", {"action": "delete", "role": "reviewer", **owner}, repo=repo, number=number)
    print(url)
    return 0


def fail(message):
    print(f"fleet verdict: {message}", file=sys.stderr)
    return 1
