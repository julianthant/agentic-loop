"""fleet verdict: the reviewer posts and records its verdict and ends its session."""

import os
import sys
from pathlib import Path

from fleet.cli.lease import _issue_number
from fleet.cli.track import TrackingError, api, session_arguments
from fleet.github.client import GitHub, GitHubError
from fleet.loop.escalation import escalations, trusted
from fleet.loop.run.advisor import advisor_lock
from fleet.orca import Orca, OrcaError


def add_parser(verbs):
    parser = verbs.add_parser("verdict", help="post the review verdict, report it to the coder and end the lease")
    parser.add_argument("verdict", choices=("PUSH", "FIX", "DIAGNOSIS"))
    parser.add_argument("--round", type=_issue_number, help="the Escalation round named in the advisor request")
    parser.add_argument("--body-file", type=Path, required=True, help="the findings, posted under the verdict line")
    session_arguments(parser, ("repo", "issue"))
    parser.set_defaults(run_verdict=run)


def run(args):
    owner = {"dispatch": os.environ.get("FLEET_DISPATCH_ID"), "terminal": os.environ.get("ORCA_TERMINAL_HANDLE")}
    if not all(owner.values()):
        return fail("FLEET_DISPATCH_ID and ORCA_TERMINAL_HANDLE must name this session")
    if (args.verdict == "DIAGNOSIS") != (args.round is not None):
        return fail("give --round for DIAGNOSIS only")
    try:
        findings = args.body_file.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError) as error:
        return fail(f"cannot read {args.body_file}: {error}")
    if not findings:
        return fail(f"{args.body_file} is empty")
    try:
        if args.verdict == "DIAGNOSIS":
            with advisor_lock(args.repo, args.issue):
                return deliver(args.repo, args.issue, args.verdict, findings, owner, round_no=args.round)
        return deliver(args.repo, args.issue, args.verdict, findings, owner)
    except (TrackingError, GitHubError, OrcaError) as error:
        return fail(str(error))


def deliver(repo, number, verdict, findings, owner, *, round_no=None):
    issue = api("issues", repo=repo, number=number)["data"]
    leases = {row["role"]: row for row in issue.get("leases") or []}
    diagnosis = verdict == "DIAGNOSIS"
    role = "advisor" if diagnosis else "reviewer"
    mine = leases.get(role)
    if mine is None:
        print(f"#{number} has no {role} lease: its {'diagnosis' if diagnosis else 'verdict'} was already delivered")
        return 0
    if {key: mine["session"][key] for key in owner} != owner:
        return fail(f"this session does not hold the {role} lease for #{number}")
    comments = trusted(issue.get("comments") or [])
    if diagnosis:
        if mine["stage"] == "Releasing":
            return fail(f"#{number}'s advisor is being released")
        request = escalations(comments).get(round_no)
        if not request or request["body"].splitlines()[-1] == "Transition: hard":
            return fail(f"#{number} has no Escalation {round_no} to answer")
        heading = f"Diagnosis: round {round_no}"
    elif not mine["commit"]:
        return fail(f"the reviewer lease for #{number} names no commit")
    else:
        heading = f"REVIEW VERDICT: {verdict} {mine['commit']}"
    # The tier line ties FIX and Diagnosis evidence to the routes that produced it.
    posted = next((c for c in comments if c["body"].split("\n", 1)[0].strip() == heading), None)
    url = posted.get("html_url") if posted else GitHub().comment(repo, number, f"{heading}\nTier: {mine['session']['tier']}\n\n{findings}")
    coder = leases.get("coder")
    if diagnosis:
        if coder:
            Orca(timeout=10).send_mail(
                to=coder["session"]["terminal"], kind="status", subject=f"{heading} for #{number}",
                body=f"{url} Continue from your progress file. Follow up with fleet escalate {number} --reason.",
                request=f"fleet:{repo}#{number}:diagnosis:{round_no}:{coder['session']['dispatch']}",
            )
        print(url)
        return 0
    if coder:
        Orca(timeout=10).send_text(coder["session"]["terminal"], f"{heading} for #{number}: {url}")
    api("leases", {"action": "verdict", "role": role, **owner, "verdict": verdict, "commit": mine["commit"],
                   "findings": findings, "log": {"kind": "verdict_posted", "text": heading}},
        repo=repo, number=number)
    print(url, flush=True)
    Orca(timeout=10).close_terminal(owner["terminal"])
    return 0


def fail(message):
    print(f"fleet verdict: {message}", file=sys.stderr)
    return 1
