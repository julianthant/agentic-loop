from functools import partial

from fleet.loop.run import board, dependency_resume, ladder, landing_cycle
from fleet.loop.run.backstop import check_backstop, publish_backstop, round_waits
from fleet.store import StoreError
from fleet.store.accounts import AccountsStoreError


def screen_failures(check):
    loop, project = check.loop, check.project
    try:
        check.flags = ladder.screen(loop, project, check.states, check_backstop(
            project, loop.tracking, loop.jobs, check.tickets, check.infos, check.active, check.now, loop.log,
            loop.orcas if not loop.paused else {}, loop.progress_window, loop._admit,
            check.snapshots, partial(dependency_resume.fresh_blocker_state, loop), loop.accounts) + check.round_flags)
        publish_backstop(loop.accounts, project.repository, check.flags, check.now,
                         round_waits(check.rows, check.states, check.leases), unprobed=check.unprobed)
    except (StoreError, AccountsStoreError) as error:
        loop.log(f"fleet loop: {project.repository}: {error}")
        check.flags = check.round_flags


def stop_when_paused(check):
    loop = check.loop
    if loop.paused:
        landing_cycle.paused(loop, check.project, check.pending, check.tickets, check.states)
        board.reconcile(loop, check.project, check.rows, check.tickets, check.states, check.leases, set())
        check.stopped = True
