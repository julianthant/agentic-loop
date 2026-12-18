from fleet.loop.decide import decide
from fleet.loop.run import actions, dependency_resume, landing_cycle, parked_wait, rounds, tells
from fleet.loop.run.closed import closed_flags
from fleet.loop.run.custody import prune_launch_holds, worker_request
from fleet.loop.run.dispatch import dispatch_flags
from fleet.loop.run.inputs import read_ticket
from fleet.store import StoreError, open_project
from fleet.store.parked import WAKING_STAGE


def read_tickets(check):
    for row in check.rows:
        ticket, info = read_ticket(row, check.loop.machine["tiers"])
        check.tickets[ticket.issue], check.infos[ticket.issue] = ticket, info


def read_rounds(check):
    loop, project = check.loop, check.project
    try:
        with open_project(project.database, accounts=loop.machine["accounts"]) as store:
            check.states, check.parked = store.ticket_rounds(project.repository), store.parked_coders()
            check.closing, check.unprobed = closed_flags(project, check.rows, check.states, loop._closed_pulls, store,
                                                         loop.jobs, loop._cleanup_reasons)
    except StoreError as error:
        loop.log(f"fleet loop: {project.repository}: {error}")
        check.stopped = True


def plan_rounds(check):
    loop, repository, states = check.loop, check.project.repository, check.states
    check.active = [lease for lease in check.leases if lease.stage != WAKING_STAGE
                    and (lease.issue not in states or states[lease.issue].state == "coding")]
    check.parked_issues = tells.parked_issues(check.rows, states, check.leases)
    check.answered = loop._answered.get(repository, set())
    check.pending, check.planned_rounds, check.round_flags = rounds.plan(
        check.tickets, states, check.leases, check.now, *loop._reviewer_answers.get(repository, ((), ())),
        evidence=dependency_resume.blocker_states(loop, repository, states, check.snapshots))


def screen_parked_waits(check):
    check.pending, check.planned_rounds, check.round_flags = parked_wait.screen(
        check.loop, check.project, check.states, check.leases, check.now,
        check.pending, check.planned_rounds, check.round_flags)


def prune_holds(check):
    prune_launch_holds(check.loop, check.project.repository, check.states, check.tickets, check.leases)


def collect_round_flags(check):
    loop, project, repository = check.loop, check.project, check.project.repository
    check.round_flags += (landing_cycle.flags(loop, project, check.pending, check.tickets)
                          + loop.custody_flags.get(repository, [])
                          + dispatch_flags(loop, repository, check.tickets, check.leases)
                          + dependency_resume.resume_flags(loop, repository, check.states, check.planned_rounds)
                          + check.closing)


def decide_actions(check):
    loop = check.loop
    check.planned = decide(check.tickets.values(), check.leases, check.now, loop._waiting, check.answered,
                           linked=loop._linked.get(check.project.repository, frozenset()))


def hold_unprovable_starts(check):
    loop, project = check.loop, check.project
    for action in check.planned:
        if action.kind == "start" and (claim := actions.read_claim(check.infos[action.issue].agent)):
            request = actions.request_key(project, action, claim=claim[0])
            issued = worker_request(loop.accounts, request)
            pane = loop.accounts.check_state(f"pane:{issued}")["result"]
            if pane and pane["count"] >= 3:
                check.round_flags.append({"repository": project.repository, "issue": action.issue, "tier": action.tier,
                                          "condition": "unprovable-pane", "at": pane["checked_at"],
                                          "reason": f"worker pane may still be live for request {issued}"})
                check.held_starts.add(action.issue)
