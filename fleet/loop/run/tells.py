from functools import partial

from fleet.accounts.worker_limits import HANDOFF, PROJECT
from fleet.loop.decide.liveness import answered_idle
from fleet.loop.decide.wait_clock import clocked
from fleet.loop.issue import decision_issue
from fleet.loop.mail.stops import purposeful
from fleet.loop.run._dependency_wait import DEPENDENCY_WAIT, PERSON_STEP
from fleet.loop.run.briefs import handoff_path
from fleet.store import open_project


def parked_issues(rows, states, leases):
    coders = {lease.issue: lease for lease in leases if lease.role == "coder"}
    return {row["number"] for row in rows
            if parked_reason(row, states.get(row["number"]), coders.get(row["number"]))}


def parked_reason(row, state, lease=None):
    step = ((row.get("card") or {}).get("step") or {}).get("text")
    blocked = state.blocked if state is not None and state.state == "coding" else None
    for text in (blocked, step):
        if text:
            reason = text.replace("`", " ").strip()
            if lease and PERSON_STEP.match(reason) and (answered_idle(lease) or clocked(lease, reason)):
                continue
            if recorded_wait(reason):
                return reason
    return None


def recorded_wait(text):
    reason = (text or "").replace("`", " ").strip()
    return bool(purposeful(reason) or DEPENDENCY_WAIT.match(reason) or PERSON_STEP.match(reason))


def unless_parked(tracking, project, lease, work, *, recovery=False):
    if lease.role == "coder":
        row = decision_issue(tracking, project.repository, lease.issue)
        with open_project(project.database) as store:
            state = store.ticket_round(project.repository, lease.issue)
            if parked_reason(row, state, lease) and not (
                    recovery and (lease.issue, lease.role) in store.answered_leases()):
                return "skipped: round is waiting"
    return work(lease)


def prompt(orca, project, action, lease):
    if answered_idle(lease):
        with open_project(project.database) as store:
            token = store.claim_answer_prompt(lease)
            if token is None:
                return
            sent = False
            try:
                if store.answer_claim_current(token):
                    orca.send_text(lease.session.terminal,
                                   "Read the answer in your mail or the issue ruling, update the card Step, and continue the round.")
                    sent = True
            finally:
                store.finish_answer_prompt(token, sent=sent)
        return
    message = ("Fleet is waiting for your next turn. Continue your ticket or report the blocker with fleet ask."
               if (lease.harness or {}).get("turn") else "Your lease is ten minutes old: run fleet lease update now.")
    orca.send_text(lease.session.terminal, message)
    with open_project(project.database) as store:
        store.mark_prompted(action.issue, action.role)


def request_handoff(loop, project, lease, reason, *, free=False):
    dispatch = lease.session.dispatch
    mode = "project" if reason == PROJECT else "ready" if free else "waiting"
    previous = loop._moves.get(dispatch)
    if previous == mode:
        return
    if previous == "ready" and mode == "waiting":
        loop._moves[dispatch] = mode
        return

    def tell(current):
        if tell_to_hand_off(loop.orcas[current.session.host], current, reason, database=project.database):
            loop._moves[dispatch] = mode

    report = {"repository": project.repository, "issue": lease.issue, "role": lease.role, "kind": "handoff"}
    loop.jobs.submit((project.repository, "move", lease.issue, lease.role, dispatch),
                     partial(loop._admit, project, lease, tell), report=report, retry=True)


def tell_to_hand_off(orca, lease, reason, *, database):
    with open_project(database) as store:
        if not store.request_move(lease, " ".join(reason.split())[:200]):
            return False
    try:
        if reason == PROJECT:
            orca.send_text(lease.session.terminal, (
                "Roadmap requested a project handoff. Finish your current step, "
                f"save progress and write a fresh handoff in {handoff_path('', lease.issue, 'coder')} under FLEET_PROJECT. "
                "Run fleet done --project-handoff from the ticket worktree. On success end your turn. "
                "Fleet will resume from the handoff when the project is running and has room."))
            return True
        why = ("The operator selected this worker for handoff in Roadmap." if reason == HANDOFF
               else f"Account over its usage threshold ({reason}); it keeps only its oldest session.")
        orca.send_text(lease.session.terminal, (
            f"{why} Finish your current step, "
            "write a handoff with /handoff, then run fleet handoff --file <that handoff>. If it prints waiting:, do no "
            "more work and end your turn: the loop texts you again when a seat frees, and you still answer its "
            "lease prompts with fleet lease update."))
    except Exception:
        with open_project(database) as store:
            store.forget_move(lease.session.dispatch)
        raise
    return True


def tell_to_resume(orca, lease, *, database):
    orca.send_text(lease.session.terminal,
                   "The handoff is no longer needed: carry on working on your ticket.")
    with open_project(database) as store:
        store.forget_move(lease.session.dispatch)


def tell_to_write_handoff(orca, lease, reason):
    orca.send_text(lease.session.terminal, (
        f"Account near its limit ({reason}): write your handoff with /handoff to "
        f"{handoff_path('', lease.issue, lease.role)} in your FLEET_PROJECT folder now, then keep working until the "
        "limit stops you. The session that restarts the ticket continues from it."))


def last_call(loop, project, lease, reason):
    host, dispatch = lease.session.host, lease.session.dispatch
    state = f"handoff due: {reason}"
    if host in loop._down() or host not in loop.orcas:
        state = "skipped: host down"
    elif dispatch not in loop._last_calls:
        def tell(current):
            tell_to_write_handoff(loop.orcas[host], current, reason)
            loop._last_calls[dispatch] = loop.clock()
        loop._submit((project.repository, "last call", lease.issue, lease.role, dispatch),
                     partial(loop._admit, project, lease, tell))
    return {"repository": project.repository, "issue": lease.issue, "role": lease.role, "kind": "last call",
            "attempt": lease.restarts, "tier": lease.session.tier, "account": lease.session.account,
            "state": state}
