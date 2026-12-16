from datetime import datetime
from functools import partial
from time import sleep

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
from fleet.loop.run.settlement import fresh_head
from fleet.store import open_project
from fleet.tracking.poller import INTERVAL


def add_parser(verbs):
    parser = verbs.add_parser("redirect-wait", help="operator: replace a resolved operator wait with a linked issue")
    parser.add_argument("issue", type=_issue_number)
    parser.add_argument("--expected", required=True, type=_text, help="exact saved operator wait")
    parser.add_argument("--dependency", required=True, type=_issue_number, help="linked blocker in this repository")
    parser.add_argument("--completed", action="store_true", help="the linked blocker has already closed as completed")
    add_common(parser, run)


def closure_time(blocker):
    try:
        return datetime.strptime(blocker.get("closed_at"), "%Y-%m-%dT%H:%M:%SZ")
    except (TypeError, ValueError):
        raise Refused(f"#{blocker['number']} has no valid closure time") from None


def completed_proof(row, blocker, state, dependency):
    repo, issue = state.key
    links = [((link.get("repository") or {}).get("nameWithOwner"), link.get("state"))
             for link in row.get("blocked_by") or () if link.get("number") == dependency]
    local = [(name, found) for name, found in links if not name or name.casefold() == repo.casefold()]
    if len(local) != 1 or not local[0][0] or local[0][1] != "CLOSED":
        raise Refused(f"#{dependency} must be linked once as a closed blocker of #{issue}")
    if (blocker.get("number") != dependency or blocker.get("state") != "closed"
            or blocker.get("state_reason") != "completed"):
        raise Refused(f"#{dependency} is not a completed dependency")
    if state.head_sha and fresh_head(repo, state.branch) != state.head_sha:
        raise Refused(f"#{issue} has no fresh branch head that matches the saved round")
    return closure_time(blocker)


def evidence(tracking, state, dependency, expected, completed):
    repo, issue = state.key
    row = decision_issue(tracking, repo, issue, allow_poll=not completed)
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
    if completed:
        blocker = decision_issue(tracking, repo, dependency, allow_poll=False)
        return ticket, info.agent, info.branch, info.gate, step, completed_proof(row, blocker, state, dependency)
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
        read = partial(evidence, controls.tracking, state, args.dependency, args.expected, args.completed)
        first = read()
        if args.completed:
            sleep(INTERVAL + 1)
        if read() != first:
            raise Refused(f"#{number} changed during verification")
        controls.accounts.reservations(store.redirect_wait, str(project.database.resolve()), state, reason)
    return {"issue": number, "blocked": reason, "changed": state.blocked != reason}
