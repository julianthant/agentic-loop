from fleet.loop.run.briefs import handoff_path
from fleet.store import open_project


def prompt(orca, project, action, lease):
    message = ("Fleet is waiting for your next turn. Continue your ticket or report the blocker with fleet ask."
               if (lease.harness or {}).get("turn") else "Your lease is ten minutes old: run fleet lease update now.")
    orca.send_text(lease.session.terminal, message)
    with open_project(project.database) as store:
        store.mark_prompted(action.issue, action.role)


def tell_to_hand_off(orca, lease, reason, *, database):
    with open_project(database) as store:
        if not store.request_move(lease, " ".join(reason.split())[:200]):
            return False
    try:
        orca.send_text(lease.session.terminal, (
            f"Account over its usage threshold ({reason}); it keeps only its oldest session. Finish your current step, "
            "write a handoff with /handoff, then run fleet handoff --file <that handoff>. If it prints waiting:, do no "
            "more work and end your turn: the loop texts you again when a seat frees, and you still answer its "
            "lease prompts with fleet lease update."))
    except Exception:
        with open_project(database) as store:
            store.forget_move(lease.session.dispatch)
        raise
    return True


def tell_to_resume(orca, lease, database):
    with open_project(database) as store:
        canceled = store.forget_move(lease.session.dispatch)
    if canceled and orca is not None:
        orca.send_text(lease.session.terminal,
                       "Your account no longer has to give up this session: carry on working on your ticket.")


def tell_to_write_handoff(orca, lease, reason):
    orca.send_text(lease.session.terminal, (
        f"Account near its limit ({reason}): write your handoff with /handoff to "
        f"{handoff_path('', lease.issue, lease.role)} in your FLEET_PROJECT folder now, then keep working until the "
        "limit stops you. The session that restarts the ticket continues from it."))
