from fleet.cli.lease import _issue_number
from fleet.cli.start import Refused, add_common
from fleet.cli.track import _text
from fleet.loop.issue import decision_issue
from fleet.loop.run._receipt import MISMATCH, receipt_candidates, resolve_receipt, settle_merged
from fleet.loop.run.advisor import advisor_lock
from fleet.loop.run.closed import clean_settled
from fleet.store import open_project
from fleet.store.events import by_hand


def add_parser(verbs):
    parser = verbs.add_parser(
        "settle-round", help="orchestrator: end a closed ticket's round whose PR merged on a different head or base")
    parser.add_argument("issue", type=_issue_number)
    parser.add_argument("--reason", required=True, type=_text, help="what the inspection found, for the event log")
    add_common(parser, lambda args, c: settle_round(c, args.issue, args.reason))


def settle_round(c, number, reason):
    project, repo = c.project, c.project.repository
    orcas = {host: c.orca(host) for host in project.hosts}
    with advisor_lock(repo, number), open_project(project.database) as store:
        row = decision_issue(c.tracking, repo, number)
        if row.get("state") != "closed":
            raise Refused(f"#{number} is not closed")
        state = store.ticket_round(repo, number)
        if state is None:
            raise Refused(f"#{number} has no round")
        if state.blocked != MISMATCH:
            raise Refused(f"#{number} is not held for a pull request that merged on a different head or base")
        registered = {resource.identity for resource in store.owned(number) if resource.kind == "pr"}
        pulls = receipt_candidates(c.tracking, repo, registered, row.get("pull_request"))
        action, pull = resolve_receipt(state, pulls, default_base=project.base_branch, root=project.root)
        if action == "open":
            raise Refused(f"#{number}: PR #{pull['number']} is open")
        if action == "none":
            raise Refused(f"#{number} has no merged pull request in tracking")
        log = by_hand("ended", f"settled PR #{pull['number']}: {reason.strip()}")
        if not settle_merged(store, state, pull, log):
            raise Refused(f"#{number} still has a session, or its round changed; run the command again")
        cleanup = []
        clean_settled(project, row, pull, c.tracking, orcas, set(), cleanup.append, store)
        kept = [f"{resource.kind} {resource.identity}" for resource in store.owned(number)]
    return {"issue": number, "pull": pull["number"], "cleanup": cleanup, "kept": kept}
