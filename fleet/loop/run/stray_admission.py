"""Admit complete issues to their configured project board."""

from functools import partial
from time import time

from fleet.github.client import GitHub
from fleet.github.tickets import (
    TicketRefused, add_existing_ticket, check_branch, milestone_number, ticket_lines, ticket_refs,
)
from fleet.loop.run.inputs import TrackingError


def check_admission(loop, project, rows, now):
    if not loop.paused:
        loop.jobs.submit((project.repository, "admit strays"),
                         partial(_admit, loop, project.repository, rows, int(now // 86400)))


def _admit(loop, repo, rows, day):
    key = f"stray_admission:{repo}"
    state = loop.accounts.check_state(key)["result"] or {"pending": {}, "logged": []}
    if state.get("day") != day:
        state.update(day=day, logged=[])
    pending = state["pending"]

    def save():
        loop.accounts.record_check(key, state | {"checked_at": time()})

    github = GitHub()
    board, milestones = None, None
    for row in rows:
        number = row["number"]
        pending_key = str(number)
        if pending_key not in pending and (row.get("state") != "open" or row.get("card")):
            continue

        def save_card(item):
            if item is None:
                pending.pop(pending_key, None)
            else:
                pending[pending_key] = item
            save()

        try:
            if pending_key in pending:
                fresh = loop.tracking.fresh_issue(repo, number)
                card = fresh.get("card") or {}
                if fresh.get("state") == "open" and card.get("id") == pending[pending_key] and not card.get("status"):
                    github.set_card_field(card["id"], "status", "Todo")
                elif fresh.get("state") == "open" and not card:
                    continue
                save_card(None)
                continue
            _check_body(row, repo)
            fresh = loop.tracking.fresh_issue(repo, number)
            if fresh.get("state") != "open" or fresh.get("card"):
                continue
            title, refs = _check_body(fresh, repo)
            if milestones is None:
                milestones = loop.tracking.milestones(repo)
            milestone = milestone_number(milestones.values(), title)
            if board is None:
                board = loop.tracking.project_board(repo)
                if board is None:
                    raise TrackingError(f"tracking has no project board for {repo}")
            add_existing_ticket(github, repo, board, number, milestone, refs, save_card)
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
