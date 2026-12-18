import os
import shlex
from contextlib import nullcontext
from functools import partial
from pathlib import Path
from time import time

from fleet.accounts.pick import pick_seat
from fleet.accounts.usage import check_accounts, configured_usage
from fleet.accounts.worker_limits import worker_id
from fleet.cli import review
from fleet.cli.lease import _issue_number, _role
from fleet.cli.start import Refused, Waiting, add_common, find_ticket
from fleet.github.checkout import GitTimeout
from fleet.loop.issue import decision_issue
from fleet.loop.mail.registration import register
from fleet.loop.run.actions import AccountHeld, Seat, launch_with_base, saved_seat, seat_full, worktree_head
from fleet.loop.run.binding import require_run
from fleet.loop.run.briefs import worker_brief
from fleet.loop.run.custody import replacement_lock
from fleet.loop.run.followups import carries_authority, is_investigation
from fleet.loop.run.inputs import read_ticket
from fleet.loop.run.ownership import fence, guarded_close, retire_predecessor
from fleet.loop.run.restart import clear_replacement_decisions, held_predecessor, report_replacement, seat_refused
from fleet.loop.run.seating import fleet_leases, seatable
from fleet.loop.run.worktree_drift import held_worktree
from fleet.orca import OrcaError
from fleet.orca.worker_environment import lease_environment
from fleet.store import custody, open_project, seats
from fleet.store.authors import reviewer_exclusions
from fleet.store.events import by_hand


def add_parser(verbs):
    parser = verbs.add_parser("handoff", help="hand this session's ticket or the orchestrator to a new session")
    parser.add_argument("--file", type=Path, help="the handoff this session wrote; a coder may omit it to hand off "
                        "from its progress.md journal")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--orchestrator", action="store_true", help="hand off the orchestrator")
    mode.add_argument("--register-orchestrator", action="store_true", help="register this session for orchestrator mail")
    parser.add_argument("--issue", type=_issue_number, default=os.environ.get("FLEET_ISSUE") or None)
    parser.add_argument("--role", type=_role, default=os.environ.get("FLEET_ROLE") or None)
    parser.add_argument("--dispatch", default=os.environ.get("FLEET_DISPATCH_ID") or None,
                        help="this session's Dispatch ID (default: FLEET_DISPATCH_ID)")
    parser.add_argument("--from", dest="terminal", default=os.environ.get("ORCA_TERMINAL_HANDLE") or None,
                        help="this session's terminal (default: ORCA_TERMINAL_HANDLE)")
    parser.set_defaults(relay_session=(("issue", "--issue"), ("role", "--role"), ("dispatch", "--dispatch"),
                                       ("terminal", "--from"), ("file", "--file")))
    add_common(parser, run)


def run(args, c):
    if args.register_orchestrator:
        if not args.terminal or not c.orca().terminal_alive(args.terminal):
            raise Refused("use a live orchestrator terminal via ORCA_TERMINAL_HANDLE or --from")
        register(c.accounts, args.terminal)
        return {"role": "orchestrator", "terminal": args.terminal}
    if args.file is None and (args.orchestrator or args.role != "coder"):
        raise Refused("a handoff needs --file; only a coder hands off from its progress.md journal")
    handoff = None if args.file is None else args.file.read_text(encoding="utf-8")
    if args.orchestrator:
        return orchestrator(c, args.file.resolve(), args.terminal)
    missing = [name for name in ("issue", "role", "dispatch") if getattr(args, name) is None]
    if missing:
        raise Refused(f"set --{', --'.join(missing)} or their FLEET_ variables")
    return ticket(c, args.issue, args.role, args.dispatch, handoff)


def ticket(c, number, role, dispatch, handoff):
    if role != "coder":
        return transfer(c, find_ticket(c, number)[1], number, role, dispatch, handoff)
    with replacement_lock(c.project.database, number, role):
        return transfer(c, current_ticket(c, number), number, role, dispatch, handoff)


def current_ticket(c, number):
    row = decision_issue(c.tracking, c.project.repository, number)
    current, info = read_ticket(row, c.machine["tiers"])
    if not current.open:
        raise Refused(f"#{number} is not an open issue in {c.project.repository}")
    if is_investigation(info.body) and not isinstance(row.get("comments"), list):
        raise Refused(f"tracking has no fresh comments for #{number}, so its follow-up grant cannot be read")
    return info


def transfer(c, info, number, role, dispatch, handoff):
    with open_project(c.project.database) as store:
        leases = {lease.role: lease for lease in store.list_leases() if lease.issue == number}
    lease = leases.get(role)
    if lease is None:
        raise Refused(f"#{number} has no {role} lease")
    if lease.session.dispatch != dispatch:
        raise Refused(f"this session does not hold #{number}'s {role} lease; stop here")
    path = c.project.root / "roadmap" / "tickets" / str(number) / f"handoff-{role}.md"
    if handoff is None:
        path.unlink(missing_ok=True)
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(handoff, encoding="utf-8")
    excluded_models = set()
    spawned_by = None
    if role == "reviewer":
        if "coder" not in leases:
            raise Refused(f"#{number} has no coder lease, so a reviewer has no model to differ from")
        coder = leases["coder"]
        with open_project(c.project.database) as store:
            excluded_models = reviewer_exclusions(store, number, lease.commit, coder)
        if excluded_models is None:
            raise Waiting(f"#{number}'s reviewer lease has no recorded author for {(lease.commit or '')[:7]}, so no "
                          "successor model can be told apart from it; this session keeps running")
        if any(entry["dispatch"] == dispatch for entry in coder.spawned):
            spawned_by = {"dispatch": coder.session.dispatch, "terminal": coder.session.terminal}
    old = lease.session
    request = f"fleet:{c.project.repository}#{number}:{role}:handoff:{old.dispatch}"
    fenceable = os.environ.get("FLEET_DISPATCH_ID") != old.dispatch
    if role == "coder" and not fenceable:
        raise Refused("cannot stop this coder inline; retry fleet handoff through the launch relay")
    try:
        seat = saved_seat(c.accounts, request) or successor_seat(c, lease, info.kind, excluded_models, departing=fenceable)
    except Waiting as error:
        seat_refused(c.accounts, lease, error)
        raise
    run = require_run(c.accounts)
    orca = c.orca(seat.host)
    worktree = held_worktree(orca, c.accounts, c.project.repository, repo=c.project.hosts[seat.host],
                             branch=info.branch, base=c.project.base_branch, issue=number)
    launch = dict(run=run, worktree=worktree, brief=successor_brief(c.project, info, lease, path if handoff is not None else None, worktree),
                  title=f"#{number} {role}", request=request, excluded_models=excluded_models,
                  environment=lease_environment(c.project.repository, number, role, c.project.database))

    same_host = fenceable and seat.host == old.host

    def stop_old():
        return fence(c.orca(old.host), c.accounts, c.machine["accounts"], c.project.database, lease, request)

    def prepare():
        if not stop_old():
            raise held_predecessor(c.accounts, c.project.database, lease, request)
        try:
            if orca.worktree_branch(worktree) != info.branch:
                raise OrcaError(f"cannot verify destination HEAD on {info.branch} after stopping the coder")
            return worktree_head(orca, worktree)
        except (OSError, OrcaError, GitTimeout) as error:
            refusal = OrcaError(f"destination HEAD lookup failed: {error}")
            refusal.refused = True
            raise refusal from error

    def successor():
        if role != "coder":
            return review.start_reviewer(orca, c.accounts, c.machine, seat, **launch), None
        return launch_with_base(orca, c.accounts, c.machine, seat, **launch, replacement_locked=True,
                                authority=partial(carries_authority, c.project, info), prepare=prepare)

    with (report_replacement(c.accounts, c.project.database, lease, request),
          open_project(c.project.database) as store):
        with custody.preserve_handoff(store, number, old) if role == "coder" else nullcontext():
            try:
                session, base = successor()
            except AccountHeld as error:
                if role == "coder" or not same_host or seat.account != old.account or not seat_full(error):
                    raise
                if store.reserve_replacement(number, role, request) != old.dispatch or not stop_old():
                    store.cancel_replacement(request)
                    raise
                session, base = successor()
            if old.dispatch != session.dispatch:
                c.accounts.reservations(seats.predecessor, c.project.database, lease, request, time())
            store.replace_session(number, role, session, previously=old, spawned_by=spawned_by, base=base,
                                  same_model_fallback=role == "reviewer" and session.route.split("/")[1] in excluded_models,
                                  log=by_hand("handed_off", f"from {old.route} on {old.account}"))
            store.update_lease(number, role, dispatch=session.dispatch, terminal=session.terminal)
    try:
        if role == "coder":
            clear_replacement_decisions(c.accounts, lease)
            c.tracking.write_card(c.project.repository, number, "agent", session.route)
    finally:
        if old.dispatch != session.dispatch:
            retire_predecessor(c.orca(old.host), c.accounts, c.machine["accounts"], c.project.database, lease, request)
    return {"issue": number, "role": role, "route": session.route, "account": session.account,
            "dispatch": session.dispatch, "terminal": session.terminal, "handoff": str(path)}


def successor_seat(c, lease, kind, excluded_models, *, departing=True):
    check_accounts(c.accounts, c.machine)
    now = time()
    seats = fleet_leases(c.accounts, c.project.database, (lease.issue, lease.role) if departing else None)
    moving = worker_id(lease) in c.machine.get("worker_handoffs", ())
    free = [account for account in seatable(configured_usage(c.accounts, c.machine, now=now), c.machine)
            if account.key.host == c.host and (not moving or account.key.account != lease.session.account)]
    tier = lease.session.tier
    seat = pick_seat(tier, kind, lease.role, c.machine["tiers"], free, seats, now=now,
                     limits=c.machine["limits"], author_models=excluded_models, split=c.machine.get("split"))
    if seat.route is None:
        reasons = "; ".join(seat.wait_reasons) or "no route"
        raise Waiting(f"no successor seat ({reasons}); this session keeps running, run fleet handoff again later")
    return Seat(c.host, seat.account.account, seat.route, tier, same_model_fallback=seat.same_model_fallback)


def successor_brief(project, info, lease, path, worktree):
    if lease.role == "coder":
        brief = worker_brief(project, info, restarted=True, worktree=worktree)
    else:
        brief = review.brief(project.repository, info.issue, lease.commit, project.database)
    if path is None:
        return f"{brief}\nThe session before you handed off from its journal: continue from the journal's last line."
    return f"{brief}\nThe session before you handed off: read {path} first and continue from it."


def orchestrator(c, path, old_terminal):
    if not old_terminal:
        raise Refused("no session terminal; set ORCA_TERMINAL_HANDLE or pass --from")
    agent, model, effort = c.machine["roles"]["orchestrator"].split("/")
    prompt = (f"Role: load the dev-auto skill. You are the orchestrator for {c.project.repository}. "
              f"The session before you handed off: read {path} first and continue from it.")
    flags = {"claude": ["--model", model, *(("--effort", effort) if effort != "-" else ())],
             "codex": ["-m", model, *(("-c", f"model_reasoning_effort={effort}") if effort != "-" else ())]}
    if agent not in flags:
        raise Refused(f"the orchestrator route's agent {agent!r} has no launch command")
    orca = c.orca()
    handle = orca.open_terminal(worktree=c.project.hosts[c.host], title="orchestrator",
                                command=shlex.join([agent, *flags[agent], prompt]))
    register(c.accounts, handle)
    guarded_close(orca, old_terminal, action="tab", accounts=c.accounts)
    return {"role": "orchestrator", "route": c.machine["roles"]["orchestrator"], "terminal": handle}
