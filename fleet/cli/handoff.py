"""fleet handoff: a session hands its ticket, or the orchestrator its tab, to a new session."""

import os
import shlex
from pathlib import Path
from time import time

from fleet.accounts.pick import pick_seat
from fleet.cli.lease import _issue_number, _role
from fleet.cli.start import Refused, Waiting, add_common, find_ticket
from fleet.loop.run import actions
from fleet.loop.run.actions import Seat
from fleet.store import LeaseSession, open_project


def add_parser(verbs):
    parser = verbs.add_parser("handoff", help="hand this session's ticket or the orchestrator to a new session")
    parser.add_argument("--file", type=Path, required=True, help="the handoff this session wrote")
    parser.add_argument("--orchestrator", action="store_true", help="hand off the orchestrator")
    parser.add_argument("--issue", type=_issue_number, default=os.environ.get("FLEET_ISSUE") or None)
    parser.add_argument("--role", type=_role, default=os.environ.get("FLEET_ROLE") or None)
    parser.add_argument("--dispatch", default=os.environ.get("FLEET_DISPATCH_ID") or None,
                        help="this session's Dispatch ID (default: FLEET_DISPATCH_ID)")
    parser.add_argument("--from", dest="terminal", default=os.environ.get("ORCA_TERMINAL_HANDLE") or None,
                        help="this session's terminal (default: ORCA_TERMINAL_HANDLE)")
    add_common(parser, run)


def run(args, c):
    handoff = args.file.read_text(encoding="utf-8")
    if args.orchestrator:
        return orchestrator(c, args.file.resolve(), args.terminal)
    missing = [name for name in ("issue", "role", "dispatch") if getattr(args, name) is None]
    if missing:
        raise Refused(f"set --{', --'.join(missing)} or their FLEET_ variables")
    return ticket(c, args.issue, args.role, args.dispatch, handoff)


def ticket(c, number, role, dispatch, handoff):
    """Start the successor, move the lease row to it, then stop this session; with no seat stop nothing."""
    _, info = find_ticket(c, number)
    with open_project(c.project.database) as store:
        leases = {lease.role: lease for lease in store.list_leases() if lease.issue == number}
    lease = leases.get(role)
    if lease is None:
        raise Refused(f"#{number} has no {role} lease")
    if lease.session.dispatch != dispatch:
        raise Refused(f"this session does not hold #{number}'s {role} lease; stop here")
    path = c.project.root / "roadmap" / "tickets" / str(number) / f"handoff-{role}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(handoff, encoding="utf-8")
    coder_route = None
    if role == "reviewer":
        if "coder" not in leases:
            raise Refused(f"#{number} has no coder lease, so a reviewer has no model to differ from")
        coder_route = leases["coder"].session.route
    seat = successor_seat(c, lease, info.kind, coder_route)
    old = lease.session
    worktree = c.orca().ensure_worktree(repo=c.project.hosts[seat.host], branch=info.branch,
                                        base=c.project.base_branch,
                                        request=f"fleet:{c.project.repository}#{number}:{role}:worktree")
    agent, model, effort = seat.route.split("/")
    # Keyed by the old session, so a rerun of this handoff finds the first successor.
    started = c.orca().start_worker(
        worktree=worktree, agent=agent, model=model, effort=None if effort == "-" else effort,
        brief=successor_brief(c.project, info, lease, path), title=f"#{number} {role} · {model}",
        request=f"fleet:{c.project.repository}#{number}:{role}:handoff:{old.dispatch}",
    )
    session = LeaseSession(started["dispatch"], started["terminal"], seat.host, seat.account, seat.route, seat.tier)
    with open_project(c.project.database) as store:
        store.replace_session(number, role, session)  # keeps started at, restarts and stage
        store.update_lease(number, role, dispatch=session.dispatch, terminal=session.terminal)
    if role == "coder":
        c.tracking.write_card(c.project.repository, number, "agent", seat.route)
    c.orca(old.host).stop_worker(old.dispatch)
    return {"issue": number, "role": role, "route": seat.route, "account": seat.account,
            "dispatch": session.dispatch, "terminal": session.terminal, "handoff": str(path)}


def successor_seat(c, lease, kind, coder_route):
    """The tier's first free route; this session's own seat counts as free, a reviewer avoids the coder's model."""
    now = time()
    with open_project(c.project.database) as store:
        seats = [other for other in store.list_leases() if (other.issue, other.role) != (lease.issue, lease.role)]
    free = [account for account in c.accounts.list_accounts(now=now) if account.key.host == c.host]
    tier = lease.session.tier
    seat = pick_seat(tier, kind, lease.role, c.machine["tiers"], free, seats, now=now,
                     limits=c.machine["limits"], coder_route=coder_route)
    if seat.route is None:
        reasons = "; ".join(seat.wait_reasons) or "no route"
        raise Waiting(f"no successor seat ({reasons}); this session keeps running, run fleet handoff again later")
    return Seat(c.host, seat.account.account, seat.route, tier)


def successor_brief(project, info, lease, path):
    if lease.role == "coder":
        brief = actions.worker_brief(project, info, restarted=True)
    else:
        update = (f"fleet lease update --db {project.database} --issue {info.issue} --role reviewer "
                  "with FLEET_DISPATCH_ID set to your Dispatch ID")
        brief = "\n".join((
            f"/goal Review {project.repository}#{info.issue} at {lease.commit} and post the verdict.",
            "Role: load the reviewer skill.",
            f"You are the reviewer for {project.repository}#{info.issue}: {info.title}",
            f"Review in this worktree on branch {info.branch}. Every ten minutes run: {update}.",
        ))
    return f"{brief}\nThe session before you handed off: read {path} first and continue from it."


def orchestrator(c, path, old_terminal):
    """Open the successor in a tab titled orchestrator with the handoff prompt, then close this session's tab."""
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
    # shortcut: no request key on a plain terminal, so a rerun after the close failed opens a second tab.
    handle = orca.open_terminal(worktree=c.project.hosts[c.host], title="orchestrator",
                                command=shlex.join([agent, *flags[agent], prompt]))
    orca.call("terminal", "close", "--terminal", old_terminal, "--tab")
    return {"role": "orchestrator", "route": c.machine["roles"]["orchestrator"], "terminal": handle}
