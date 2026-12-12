from functools import partial
from time import time

from fleet.github.client import GitHub
from fleet.github.tickets import (
    TicketRefused, add_existing_ticket, check_branch, milestone_number, resume_existing_ticket, ticket_lines, ticket_refs,
)
from fleet.loop.issue import decision_issue
from fleet.loop.run.filing import ORIGIN
from fleet.loop.run.inputs import TrackingError
from fleet.store.runs import bug_tickets


def check_admission(loop, project, rows, now):
    if not loop.paused:
        loop.jobs.submit((project.repository, "admit strays"),
                         partial(_admit, loop, project, rows, int(now // 86400)))


def _filing_holds(row, database):
    return bool(ORIGIN.search(row.get("body") or "")) and not any(
        bug["issue"] == row["number"] and bug["stage"] == "complete" for bug in bug_tickets(database))


def _admit(loop, project, rows, day):
    repo = project.repository
    key = f"stray_admission:{repo}"
    state = loop.accounts.check_state(key)["result"] or {"pending": {}, "logged": []}
    if state.get("day") != day:
        state.update(day=day, logged=[])
    pending = state["pending"]

    def save():
        loop.accounts.record_check(key, state | {"checked_at": time()})

    github = GitHub()
    board, milestones = None, None

    def get_board():
        nonlocal board
        if board is None:
            board = loop.tracking.project_board(repo)
            if board is None:
                raise TrackingError(f"tracking has no project board for {repo}")
        return board

    for row in rows:
        number = row["number"]
        pending_key = str(number)
        if row.get("state") == "open" and not row.get("card") and _filing_holds(row, project.database):
            continue
        if pending_key not in pending and (row.get("state") != "open" or row.get("card")):
            continue

        def save_attempt(attempt):
            if attempt is None:
                pending.pop(pending_key, None)
            else:
                pending[pending_key] = attempt
            save()

        try:
            if pending_key in pending:
                if resume_existing_ticket(github, repo, get_board(), number, pending[pending_key], save_attempt):
                    save_attempt(None)
                    continue
            _check_body(row, repo)
            fresh = decision_issue(loop.tracking, repo, number)
            if fresh.get("state") != "open" or fresh.get("card"):
                continue
            title, refs = _check_body(fresh, repo)
            if milestones is None:
                milestones = loop.tracking.milestones(repo)
            milestone = milestone_number(milestones.values(), title)
            add_existing_ticket(github, repo, get_board(), number, milestone, refs, save_attempt)
        except TicketRefused as error:
            if number not in state["logged"]:
                state["logged"].append(number)
                save()
                loop.log(f"fleet loop: {repo}#{number}: stray ticket: {error}")
        except (RuntimeError, ValueError, KeyError, TypeError) as error:
            loop.log(f"fleet loop: {repo}#{number}: ticket admission failed: {error}")


def _check_body(row, repo):
    lines = ticket_lines(row.get("body") or "")
    check_branch(lines["Branch"])
    return lines["Milestone"], ticket_refs(lines, repo)
