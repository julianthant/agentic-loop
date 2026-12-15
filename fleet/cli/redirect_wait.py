from fleet.cli.force_land import require_operator
from fleet.cli.lease import _issue_number
from fleet.cli.start import Refused, add_common
from fleet.cli.track import _text
from fleet.loop.decide import held_or_nonwork
from fleet.loop.issue import decision_issue
from fleet.loop.run._dependency_wait import PERSON_STEP
from fleet.loop.run.advisor import advisor_lock
from fleet.loop.run.gates import queued_gate
from fleet.loop.run.inputs import read_ticket
from fleet.loop.run.seating import read_claim
from fleet.store import open_project


def add_parser(verbs):
    parser = verbs.add_parser("redirect-wait", help="operator: replace a resolved operator wait with a linked open issue")
    parser.add_argument("issue", type=_issue_number)
    parser.add_argument("--expected", required=True, type=_text, help="exact saved operator wait")
    parser.add_argument("--dependency", required=True, type=_issue_number, help="open blocker in this repository")
    add_common(parser, run)


def evidence(tracking, state, dependency, expected):
    repo, issue = state.key
    row = decision_issue(tracking, repo, issue)
    if (row.get("number") != issue or row.get("blocked_by_stale") or not row.get("card")
            or not row.get("round")):
        raise Refused(f"#{issue} needs a fresh ticket, card and blocker list")
    ticket, info = read_ticket(row)
    if not ticket.open or held_or_nonwork(ticket) or info.branch != state.branch:
        raise Refused(f"#{issue} must be open, unheld and on the saved branch")
    if state.source == "gate" and queued_gate(state).get("gate") != info.gate:
        raise Refused(f"#{issue} has a different landing gate")
    if state.head_sha and ticket.head and ticket.head != state.head_sha:
        raise Refused(f"#{issue} has a different pull request head")
    step = (row["card"].get("step") or {}).get("text") or ""
    if step.strip().casefold().startswith("waiting on:") and step not in (expected, state.blocked):
        raise Refused(f"#{issue} has a different card wait")
    saved = row["round"]
    if (read_claim(info.agent) or row.get("leases") or row.get("waiting") or saved.get("asking") or saved.get("hold")
            or any(saved.get(key) != getattr(state, key) for key in ("state", "blocked", "ci_rounds", "fix_rounds"))):
        raise Refused(f"#{issue} has a claim, lease, question, hold or changed round")
    if (repo.casefold(), dependency) not in {((name or repo).casefold(), n) for name, n in ticket.blocker_refs}:
        raise Refused(f"#{dependency} must be linked as an open blocker of #{issue}")
    blocker = decision_issue(tracking, repo, dependency)
    if blocker.get("number") != dependency or blocker.get("state") != "open":
        raise Refused(f"#{dependency} is not an open dependency")
    return ticket, info.agent, info.branch, info.gate, step


def run(args, controls):
    project, number = controls.project, args.issue
    repo = project.repository
    reason = f"Waiting on: issue:{args.dependency}"
    with advisor_lock(repo, number), open_project(project.database) as store:
        require_operator(store)
        state = store.ticket_round(repo, number)
        if (not state or state.state != "coding" or not PERSON_STEP.match(args.expected.replace("`", " ").strip())
                or state.blocked not in (args.expected, reason) or number == args.dependency):
            raise Refused(f"#{number} needs a matching operator wait and a distinct dependency")
        before = evidence(controls.tracking, state, args.dependency, args.expected)
        if before != evidence(controls.tracking, state, args.dependency, args.expected):
            raise Refused(f"#{number} changed during verification")
        controls.accounts.reservations(store.redirect_wait, str(project.database.resolve()), state, reason)
    return {"issue": number, "blocked": reason, "changed": state.blocked != reason}
