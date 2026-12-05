"""The work behind start, restart and prompt; each step is safe to repeat after a crash."""

import re
from dataclasses import dataclass
from pathlib import Path
from time import time

from fleet.accounts.usage import hold_for_quota
from fleet.store import LeaseExists, LeaseSession, open_project

LIMIT_SCREEN = re.compile(r"usage limit|hit your limit|limit reached|quota exceeded|out of credits", re.IGNORECASE)
LIMIT_LINES = 15
QUOTA_HOLD = 60 * 60


@dataclass(frozen=True)
class Project:
    repository: str
    root: Path
    database: Path
    base_branch: str
    hosts: dict  # host name to the checkout path Orca uses on that host


@dataclass(frozen=True)
class Seat:
    host: str
    account: str
    route: str
    tier: str


def request_key(project, action):
    """Orca replays a worker start for a repeated key, so a rerun after a crash finds the first worker."""
    return f"fleet:{project.repository}#{action.issue}:{action.role}:{action.attempt}"


def worker_brief(project, info, *, restarted):
    lease = (f"fleet lease update --db {project.database} --issue {info.issue} --role coder "
             "with FLEET_DISPATCH_ID set to your Dispatch ID")
    progress = project.root / "roadmap" / "tickets" / str(info.issue) / "progress.md"
    lines = [
        f"/goal Implement {project.repository}#{info.issue} and merge it with green CI.",
        "Role: load the worker skill.",
        f"You are the coder for {project.repository}#{info.issue}: {info.title}",
        f"Work on branch {info.branch} in this worktree. Every ten minutes run: {lease}.",
        f"Keep your progress in {progress}.",
    ]
    if restarted:
        lines.append(f"A session before you stopped: read {progress} and continue from its next step.")
    return "\n".join(lines)


def start_worker(orca, project, info, seat, action):
    """Ensure the worktree and start one coder; return its session."""
    path = orca.ensure_worktree(repo=project.hosts[seat.host], branch=info.branch,
                                base=project.base_branch, request=request_key(project, action) + ":worktree")
    agent, model, effort = seat.route.split("/")
    started = orca.start_worker(
        worktree=path, agent=agent, model=model, effort=None if effort == "-" else effort,
        brief=worker_brief(project, info, restarted=action.kind == "restart"),
        title=f"#{info.issue} coder · {model}", request=request_key(project, action),
    )
    return LeaseSession(started["dispatch"], started["terminal"], seat.host, seat.account, seat.route, seat.tier)


def start(tracking, orca, project, info, seat, action):
    # The claim is the Agent state; Status leaves Todo only after the lease opens, so a crash in
    # between reruns this start under the same Orca request key and finds the first worker.
    tracking.write_card(project.repository, action.issue, "stage", "Coding")
    session = start_worker(orca, project, info, seat, action)
    with open_project(project.database) as store:
        try:
            store.open_lease(action.issue, "coder", repository=project.repository, stage="Coding",
                             session=session)
        except LeaseExists:
            pass
    tracking.write_card(project.repository, action.issue, "agent", seat.route)
    tracking.write_card(project.repository, action.issue, "status", "In Progress")


def restart(orca, old_orca, accounts, project, info, seat, action, lease, *, now=time):
    """Read the dead screen once, hold a limited account, then start a fresh coder in the same worktree.

    old_orca is None when the dead session's host is down: its screen cannot be read nor its worker stopped.
    """
    old = lease.session
    screen = ""
    if old_orca is not None:
        try:
            screen = "\n".join(old_orca.read_tail(old.terminal, lines=LIMIT_LINES))
        except Exception:  # an unreadable screen is not a usage limit
            pass
    if LIMIT_SCREEN.search(screen):
        for account in accounts.list_accounts():
            if (account.key.host, account.key.agent, account.key.account) == (
                    old.host, old.route.split("/")[0], old.account):
                # shortcut: holds one hour; read the reset time from the screen when providers print one reliably.
                hold_for_quota(accounts, account.key, resets_at=now() + QUOTA_HOLD)
                if (seat.host, seat.account, seat.route.split("/")[0]) == (
                        account.key.host, account.key.account, account.key.agent):
                    raise RuntimeError("the chosen account just reached its limit; the retry picks another")
    session = start_worker(orca, project, info, seat, action)
    # A rerun after a crash may already have recorded the new session.
    if old_orca is not None and old.dispatch != session.dispatch:
        try:
            old_orca.stop_worker(old.dispatch)
        except Exception:  # the dead session may already be gone
            pass
    with open_project(project.database) as store:
        store.replace_session(action.issue, "coder", session)
        store.raise_restarts(action.issue, "coder", previously=action.attempt - 1)
        # The new session has not run lease update yet; without this the next check would restart it again.
        store.update_lease(action.issue, "coder", dispatch=session.dispatch, terminal=session.terminal)


def prompt(orca, project, action, lease):
    orca.send_text(lease.session.terminal, "Your lease is ten minutes old: run fleet lease update now.")
    with open_project(project.database) as store:
        store.mark_prompted(action.issue, action.role)
