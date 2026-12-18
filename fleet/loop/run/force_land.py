from fleet.github.landing import LandingPulls
from fleet.github.branches import worker_branch_problem
from fleet.post_signature import FLEET
from fleet.loop.escalation import trusted
from fleet.loop.issue import decision_issue
from fleet.loop.run._receipt import settle_merged
from fleet.loop.run.advisor import advisor_lock
from fleet.loop.run.closed import clean_settled
from fleet.loop.run.custody import replacement_lock
from fleet.loop.run.inputs import read_ticket
from fleet.loop.run.landing_tracking import check_group
from fleet.loop.run.metadata import with_closing
from fleet.store import open_project
from fleet.store.authors import COMMIT


def force_land(project, tracking, orcas, issue, reason):
    repo = project.repository
    with (replacement_lock(project.database, issue, "reviewer"), advisor_lock(repo, issue),
          open_project(project.database) as store):
        state = store.ticket_round(repo, issue)
        if not state or not COMMIT.fullmatch(state.head_sha or ""):
            raise RuntimeError(f"#{issue} has no recorded head")
        row = decision_issue(tracking, repo, issue)
        ticket, info = read_ticket(row)
        if info.branch != state.branch or worker_branch_problem(state.branch) or state.branch == project.base_branch:
            raise RuntimeError("recorded branch does not match the ticket task branch")
        pulls = LandingPulls(repo, state.branch, project.base_branch)

        def prepare(pull):
            if not ticket.open:
                raise RuntimeError(f"#{issue} is closed")
            check_group(tracking, repo, row, pull, store)
            number = pull["number"]
            marker = f"<!-- fleet-force-land {number} {state.head_sha} -->"
            if not any(marker in comment["body"] for comment in trusted(info.comments)):
                body = f"Fleet force-land PR #{number} at {state.head_sha}: {reason.strip()}\n\n{marker}"
                pulls.github.comment(repo, issue, body, by=FLEET)
            title, body = with_closing(issue, pull["title"], pull["body"], info.plan)
            if (title, body) != (pull["title"], pull["body"]):
                pulls.rewrite(number, title, body)
            store.record_owned(issue, "pr", "", str(number))

        previous = store.take_force_slot(state)
        try:
            receipt = pulls.force_merge(state.head_sha, prepare)
            pull = {"number": receipt["number"], "state": receipt["state"], "base": {"ref": receipt["baseRefName"]},
                    "head": {"ref": receipt["headRefName"], "sha": receipt["headRefOid"],
                             "repo": {"full_name": receipt["headRepository"]["nameWithOwner"]}}}
            if not settle_merged(store, state, pull):
                raise RuntimeError("merged, but the round changed before cleanup")
        finally:
            store.restore_force_slot(state, previous)
        cleanup = []
        clean_settled(project, row, pull, tracking, orcas, set(), cleanup.append, store)
        return {"issue": issue, "pull": pull["number"], "head": state.head_sha, "cleanup": cleanup}
