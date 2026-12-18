import os
import sys
from pathlib import Path

from fleet.cli import track
from fleet.cli.lease import _issue_number
from fleet.cli.track import TrackingError, api, session_arguments
from fleet.config.machine import load_machine, orca_target
from fleet.config.project import ConfigError
from fleet.github.client import GitHub, GitHubError
from fleet.post_signature import lease_signature
from fleet.loop.escalation import escalations, transitioned, trusted
from fleet.loop.issue import decision_issue
from fleet.loop.run.advisor import advisor_lock, relay_diagnosis
from fleet.orca import Orca, OrcaError
from fleet.store import StoreError, open_project
from fleet.store.diagnoses import link_diagnosis, record_diagnosis


def add_parser(verbs):
    parser = verbs.add_parser("verdict", help="submit a review verdict or advisor diagnosis")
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
    except (TrackingError, GitHubError, OrcaError, StoreError) as error:
        return fail(str(error))


def deliver(repo, number, verdict, findings, owner, *, round_no=None):
    issue = decision_issue(track, repo, number)
    leases = {row["role"]: row for row in issue.get("leases") or []}
    if verdict != "DIAGNOSIS":
        return deliver_review(repo, number, verdict, findings, owner, leases, issue.get("comments") or [])
    mine = leases.get("advisor")
    if mine is None:
        return fail(f"#{number} has no advisor lease")
    if {key: mine["session"][key] for key in owner} != owner:
        return fail(f"this session does not hold the advisor lease for #{number}")
    comments = trusted(issue.get("comments") or [])
    if mine["stage"] == "Releasing":
        return fail(f"#{number}'s advisor is being released")
    request = escalations(comments).get(round_no)
    if not request or transitioned(request):
        return fail(f"#{number} has no Escalation {round_no} to answer")
    if not (db := os.environ.get("FLEET_DB")):
        return fail("FLEET_DB must name the project database")
    heading = f"Diagnosis: round {round_no}"
    found = next((c for c in comments if c["body"].split("\n", 1)[0].strip() == heading), None)
    prefix = f"{heading} for #{number}"
    next_step = f"Continue from your progress file. Follow up with fleet escalate {number} --reason."
    with open_project(db) as store, store.owned_lease(number, "advisor", **owner):
        record_diagnosis(store, number, round_no, f"{prefix}\n\n{findings}\n\n"
                         f"https://github.com/{repo}/issues/{number}\n{next_step}")
    url = found.get("html_url") if found else GitHub().comment(
        repo, number, f"{heading}\nTier: {mine['session']['tier']}\n\n{findings}", by=lease_signature(mine))
    with open_project(db) as store, store.owned_lease(number, "advisor", **owner):
        link_diagnosis(store, number, round_no, f"{prefix}: {url} {next_step}")
    tell_coder(db, repo, number, round_no)
    print(url)
    return 0


def tell_coder(db, repo, number, round_no):
    try:
        delivered = relay_diagnosis(db, repo, number, round_no,
                                    lambda host: Orca(timeout=10, **orca_target(load_machine(), host)))
        reason = "no coder can take it now"
    except (OrcaError, ConfigError) as error:
        delivered, reason = False, error
    if not delivered:
        print(f"The coder was not reached ({reason}). The diagnosis is kept and the loop sends it to the ticket's coder.")


def published_receipt(repo, number, owner, endpoint=None):
    try:
        where = {"repo": repo, "number": number}
        if endpoint:
            where["endpoint"] = endpoint
        receipt = api("leases", {"action": "verdict_receipt", "role": "reviewer", **owner}, **where)
    except TrackingError as error:
        return fail(str(error))
    print(receipt["url"])
    return 0


def deliver_review(repo, number, verdict, findings, owner, leases, comments):
    mine = leases.get("reviewer")
    if not mine:
        return published_receipt(repo, number, owner)
    if {key: mine["session"][key] for key in owner} != owner:
        return fail(f"this session does not hold the reviewer lease for #{number}")
    if not mine["commit"]:
        return fail(f"the reviewer lease for #{number} names no commit")
    body = {"action": "verdict", "role": "reviewer", **owner, "verdict": verdict, "findings": findings,
            "commit": mine["commit"], "log": {"kind": "verdict_posted", "text": f"REVIEW VERDICT: {verdict} {mine['commit']}"}}
    stored = api("leases", body, repo=repo, number=number)
    if stored.get("legacy"):
        heading = f"REVIEW VERDICT: {verdict} {mine['commit']}"
        existing = next((c for c in trusted(comments) if c["body"].split("\n", 1)[0].strip() == heading), None)
        url = existing.get("html_url") if existing else GitHub().comment(
            repo, number, f"{heading}\nTier: {mine['session']['tier']}\n\n{findings}", by=lease_signature(mine))
        if coder := leases.get("coder"):
            Orca(timeout=10).send_text(coder["session"]["terminal"], f"{heading} for #{number}: {url}")
        api("leases", {"action": "delete", "role": "reviewer", **owner, "log": body["log"],
                       "verdict_url": url, "commit": mine["commit"]}, repo=repo, number=number)
        print(url)
        return 0
    if not stored["accepted"]:
        return fail(f"the reviewer lease for #{number} reviews {(stored.get('reviewed') or '')[:7]}, not "
                    f"{(stored['sha'] or '')[:7]}: the verdict was kept as evidence only")
    if (stored["verdict"], stored["findings"]) != (verdict, findings):
        print(f"{stored['sha'][:7]} already has the recorded verdict {stored['verdict']}; it was kept")
    print(stored["url"] or f"Recorded {stored['verdict']} for {stored['sha'][:7]}. Fleet will publish it.")
    return 0


def fail(message):
    print(f"fleet verdict: {message}", file=sys.stderr)
    return 1
