"""fleet verdict: the reviewer posts and records its verdict and ends its session."""

import os
import sys
from types import SimpleNamespace
from pathlib import Path

from fleet.cli.lease import _issue_number
from fleet.cli.track import TrackingError, api, session_arguments
from fleet.github.client import GitHub, GitHubError
from fleet.loop.escalation import escalations, trusted
from fleet.loop.run.advisor import advisor_lock
from fleet.loop.run.settlement import posted
from fleet.orca import Orca, OrcaError
from fleet.store.verdicts import verdict_body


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
    if verdict != "DIAGNOSIS":
        return deliver_review(repo, number, verdict, findings, owner, leases)
    mine = leases.get("advisor")
    if mine is None:
        print(f"#{number} has no advisor lease: its diagnosis was already delivered")
        return 0
    if {key: mine["session"][key] for key in owner} != owner:
        return fail(f"this session does not hold the advisor lease for #{number}")
    comments = trusted(issue.get("comments") or [])
    if mine["stage"] == "Releasing":
        return fail(f"#{number}'s advisor is being released")
    request = escalations(comments).get(round_no)
    if not request or request["body"].splitlines()[-1] == "Transition: hard":
        return fail(f"#{number} has no Escalation {round_no} to answer")
    heading = f"Diagnosis: round {round_no}"
    found = next((c for c in comments if c["body"].split("\n", 1)[0].strip() == heading), None)
    url = found.get("html_url") if found else GitHub().comment(repo, number, f"{heading}\nTier: {mine['session']['tier']}\n\n{findings}")
    if coder := leases.get("coder"):
        Orca(timeout=10).send_mail(
            to=coder["session"]["terminal"], kind="status", subject=f"{heading} for #{number}",
            body=f"{url} Continue from your progress file. Follow up with fleet escalate {number} --reason.",
            request=f"fleet:{repo}#{number}:diagnosis:{round_no}:{coder['session']['dispatch']}",
        )
    print(url)
    return 0


def deliver_review(repo, number, verdict, findings, owner, leases):
    mine = leases.get("reviewer")
    body = {"action": "verdict", "role": "reviewer", **owner, "verdict": verdict, "findings": findings,
            "log": {"kind": "verdict_posted", "text": f"REVIEW VERDICT: {verdict}"}}
    if mine and {key: mine["session"][key] for key in owner} == owner:
        if not mine["commit"]:
            return fail(f"the reviewer lease for #{number} names no commit")
        body.update(commit=mine["commit"], log={"kind": "verdict_posted", "text": f"REVIEW VERDICT: {verdict} {mine['commit']}"})
    try:
        stored = api("leases", body, repo=repo, number=number)
    except TrackingError as error:
        if mine is None and "HTTP 404" in str(error):
            print(f"#{number} has no reviewer lease: its verdict was already delivered")
            return 0
        raise
    if not stored["accepted"]:
        return fail(f"the reviewer lease for #{number} reviews {(stored.get('reviewed') or '')[:7]}, not "
                    f"{(stored['sha'] or '')[:7]}: the verdict was kept as evidence only")
    text = verdict_body(SimpleNamespace(**stored))
    url = stored["url"]
    if not url:
        url = posted(api("issues", repo=repo, number=number)["data"].get("comments") or [], text)
        url = url or GitHub().comment(repo, number, text)
        api("leases", {"action": "published", "role": "reviewer", **owner, "commit": stored["sha"], "url": url},
            repo=repo, number=number)
    if (stored["verdict"], stored["findings"]) != (verdict, findings):
        print(f"{stored['sha'][:7]} already has the recorded verdict {stored['verdict']}; it was kept")
    if coder := leases.get("coder"):
        try:
            Orca(timeout=10).send_mail(
                to=coder["session"]["terminal"], kind="status", subject=f"REVIEW VERDICT: {stored['verdict']} for #{number}",
                body=url, request=f"fleet:{repo}#{number}:verdict:{stored['sha']}:{coder['session']['dispatch']}")
        except OrcaError as error:
            print(f"could not notify the coder: {error}", file=sys.stderr)
    print(url, flush=True)
    Orca(timeout=10).close_terminal(owner["terminal"])
    return 0


def fail(message):
    print(f"fleet verdict: {message}", file=sys.stderr)
    return 1
