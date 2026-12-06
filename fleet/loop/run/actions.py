"""The work behind start, restart and prompt; each step is safe to repeat after a crash."""

import hashlib
import json
import re
import shlex
from dataclasses import dataclass
from pathlib import Path
from time import time
from urllib.parse import urlsplit

from fleet.accounts.pick import account_limit
from fleet.accounts.usage import hold_for_quota, sign_in_refused
from fleet.config.machine import orca_account
from fleet.github.client import GitHubError, gh
from fleet.loop.run.binding import coordinator
from fleet.orca.adapter import OrcaError, retry_id
from fleet.orca.launch import launch_dispatch, launch_operation
from fleet.store import LeaseExists, LeaseSession, open_project
from fleet.store.accounts import SIGN_IN_REQUIRED, AccountKey

LIMIT_SCREEN = re.compile(r"usage limit|hit your limit|limit reached|quota exceeded|out of credits", re.IGNORECASE)
LIMIT_LINES = 15
QUOTA_HOLD = 60 * 60


class SignInRefused(OrcaError):
    pass


@dataclass(frozen=True)
class Project:
    repository: str
    root: Path
    database: Path
    base_branch: str
    hosts: dict  # host name to the checkout path Orca uses on that host
    work_dir: str | None = None  # the project's task-material folder, relative to root


@dataclass(frozen=True)
class Seat:
    host: str
    account: str
    route: str
    tier: str
    claim: str = ""  # the start's claim token; empty for a restart


def account_tag(account):
    """A public stand-in for an account name, so the card can name the claimed seat.

    Six hex digits tell a host's few accounts apart but match too many names to confirm a guessed one.
    """
    return hashlib.sha256(account.encode()).hexdigest()[:6]


def claim_text(seat):
    return f"claim {seat.claim} {seat.host} {seat.route} {account_tag(seat.account)}"


def read_claim(agent):
    """Return (token, host, route, account tag) from a card's Agent text written by claim_text, or None."""
    words = (agent or "").split()
    return tuple(words[1:]) if len(words) == 5 and words[0] == "claim" else None


def claimed_seat(agent, accounts, tier):
    """The seat an earlier, unfinished start claimed on the card, so a rerun records the worker's seat; else None."""
    claim = read_claim(agent)
    if claim is None:
        return None
    token, host, route, tag = claim
    for account in accounts:
        if (account.key.host, account.key.agent) == (host, route.split("/")[0]) and \
                account_tag(account.key.account) == tag:
            return Seat(host, account.key.account, route, tier, token)
    return None  # the claimed account is gone from the configuration: claim again


def request_key(project, action, *, seat=None, lease=None):
    """Orca replays a worker start for a repeated key, so a rerun after a crash finds the first worker.

    A start is keyed by its claim and a restart by its lease's start time and attempt, so a ticket that
    returns to Todo, or a new lease life, never replays an earlier, finished worker. A definite refusal
    of this key is counted apart, in worker_request, so the next attempt is a new Orca request.
    """
    life = f"claim-{seat.claim}" if action.kind == "start" else f"{lease.started_at!r}:{action.attempt}"
    return f"fleet:{project.repository}#{action.issue}:{action.role}:{life}"


def _refusal_kind(request):
    return f"worker_refusal:{request}"


def worker_request(accounts, request):
    """The Orca request for this attempt. A recorded refusal takes the next key; otherwise this key.

    An unknown outcome records nothing, so the next attempt joins the same request.
    """
    count = (accounts.check_state(_refusal_kind(request))["result"] or {}).get("count") or 0
    return request if not count else f"{request}:retry:{count}"


def worker_start_key(issued):
    return f"worker_start:{retry_id(issued)}"


def note_worker_refusal(accounts, request):
    kind = _refusal_kind(request)
    prior = accounts.check_state(kind)["result"] or {}
    checked_at = max(time(), float(prior.get("checked_at") or 0)) + 1
    accounts.record_check(kind, {"checked_at": checked_at, "count": int(prior.get("count") or 0) + 1})


def session_lines(repository, issue, role, database, *, remote_worktree=None, tracking_url=None):
    """Give the worker its Fleet session arguments through the brief."""
    env = ["env"]
    names = {"REPO": repository, "ISSUE": issue, "ROLE": role}
    api_url = ""
    if remote_worktree:
        env += ["-u", "FLEET_DB"]
        names["PROJECT"] = remote_worktree
        if tracking_url and urlsplit(tracking_url).hostname not in ("localhost", "127.0.0.1", "::1"):
            fallback = re.sub(r'([\\\x60"$}])', r"\\\1", tracking_url)
            api_url = f' FLEET_API_URL="${{FLEET_API_URL:-{fallback}}}"'
    else:
        database = Path(database).absolute()
        names.update(DB=database, PROJECT=database.parent.parent)
    prefix = shlex.join([*env, *(f"FLEET_{name}={value}" for name, value in names.items())]) + api_url + \
        " FLEET_DISPATCH_ID='<your Dispatch ID>'"
    return [
        *(["Set FLEET_API_TOKEN and a reachable FLEET_API_URL in the worker host's environment."]
          if remote_worktree else []),
        f"Run every fleet command as `{prefix} fleet <verb> ...`, with your Dispatch ID from Orca filled in.",
        f"Every ten minutes run: `{prefix} fleet lease update`.",
    ]


def handoff_path(root, issue, role):
    return Path(root) / "roadmap" / "tickets" / str(issue) / f"handoff-{role}.md"


def worker_brief(project, info, *, restarted, remote_worktree=None, tracking_url=None):
    root = Path(remote_worktree) if remote_worktree else project.root
    progress = root / "roadmap" / "tickets" / str(info.issue) / "progress.md"
    lines = [
        f"/goal Implement {project.repository}#{info.issue} and merge it with green CI.",
        "Role: load the worker skill.",
        f"You are the coder for {project.repository}#{info.issue}: {info.title}",
        f"Work on branch {info.branch} in this worktree.",
        *session_lines(project.repository, info.issue, "coder", project.database,
                       remote_worktree=remote_worktree, tracking_url=tracking_url),
        f"Keep your progress in {progress}.",
    ]
    if restarted:
        handoff = handoff_path(root, info.issue, "coder")
        lines.append(f"A session before you stopped: read {handoff} if it exists, then {progress}, "
                     "and continue from its next step.")
    return "\n".join(lines)


def goal_first_brief(brief, dispatch, run):
    """A launched session gets no Orca preamble, so its brief names its lease identity and the loop's Run."""
    brief = brief.replace("FLEET_DISPATCH_ID='<your Dispatch ID>'", f"FLEET_DISPATCH_ID={dispatch} FLEET_RUN={run}")
    return brief.replace(", with your Dispatch ID from Orca filled in", "") + (
        "\nOrca gives this session no Dispatch: ask with fleet ask and send no orca orchestration mail.")


def off_loop_host(host, agent, machine):
    """A goal-first agent off the loop host could not mail its questions to the loop's Run, which lives there."""
    return agent in machine.get("goal_first", ()) and host != machine["accounts"].get("local_host", "local")


def seatable(accounts, machine):
    return [account for account in accounts if not off_loop_host(account.key.host, account.key.agent, machine)]


def unreserved_off_host_claim(accounts, machine, project, action, seat):
    """A claimed seat a goal-first agent may not take, whose start reserved no Orca request: a decision, not a start.

    Replacing the claim automatically could race a paused start of it, so the orchestrator clears the claim instead.
    """
    if not off_loop_host(seat.host, seat.route.split("/")[0], machine):
        return False
    key = f"worker_start:{retry_id(worker_request(accounts, request_key(project, action, seat=seat)))}"
    return accounts.check_state(key)["result"] is None


def launch_worker(orca, accounts, machine, seat, *, run, worktree, brief, title, request):
    current = getattr(orca, "coordinator", None)
    if current:
        # The terminal is the loop tab recorded now, not the one saved on an earlier request.
        orca.coordinator = coordinator(accounts) or current
    issued = worker_request(accounts, request)
    key = worker_start_key(issued)
    saved = accounts.check_state(key)["result"]
    if saved:
        if (saved["run"], saved["host"]) != (run, seat.host):
            raise OrcaError("this worker request belongs to a different Run or host")
        seat = Seat(saved["host"], saved["account"], saved["route"], saved["tier"])
        account = saved["orca_account"]
    else:
        account = orca_account(machine, seat.account)
    agent, model, effort = seat.route.split("/")
    if saved:
        # A retry replays the saved attempt's way of starting and its prompt, whatever the config or ticket now say.
        goal_first, operation, brief = "operation" in saved, saved.get("operation"), saved.get("brief", brief)
    else:
        goal_first = agent in machine.get("goal_first", ())
        if goal_first and off_loop_host(seat.host, agent, machine):
            raise OrcaError(f"{agent} starts with /goal only on the loop host, not on {seat.host}")
        operation = launch_operation(issued, int(time() * 1000)) if goal_first else None
        if goal_first:
            brief = goal_first_brief(brief, launch_dispatch(issued), run)
    intent = {"run": run, "host": seat.host, "account": seat.account, "route": seat.route, "tier": seat.tier,
              "orca_account": account, **({"operation": operation, "brief": brief} if goal_first else {})}

    def reserve():
        # Orca's request key can replay a worker after usage and the picker's preferred account have changed.
        prior = accounts.check_state(key)["result"]
        if prior is None:
            if any(row.key == account_key(seat) and row.reason == SIGN_IN_REQUIRED for row in accounts.list_accounts()):
                raise SignInRefused(SIGN_IN_REQUIRED)
            accounts.record_check(key, intent | {"checked_at": time()})
        elif {name: value for name, value in prior.items() if name != "checked_at"} != intent:
            # Another caller won the reservation, perhaps with the other way of starting; the retry replays it.
            raise OrcaError("this worker request already reserved a different seat or way of starting; retry it")

    try:
        started = orca.start_worker(
            worktree=worktree, agent=agent, model=model, effort=None if effort == "-" else effort,
            account=account, run=run, brief=brief, title=f"{title} · {model}", request=issued, before_start=reserve,
            goal_first=goal_first, operation=operation,
        )
    except OrcaError as error:
        if error.refused:
            note_worker_refusal(accounts, request)
            if sign_in_refused(str(error)) or sign_in_refused((error.code or "").replace("_", " ")):
                accounts.record_sign_in_hold(account_key(seat))
                raise SignInRefused(SIGN_IN_REQUIRED) from error
        raise
    return LeaseSession(started["dispatch"], started["terminal"], seat.host, seat.account, seat.route, seat.tier)


def start_worker(orca, accounts, project, info, seat, action, key, *, run, machine, tracking_url=None):
    """Ensure the worktree and start one coder under the request key; return its session."""
    path = orca.ensure_worktree(repo=project.hosts[seat.host], branch=info.branch,
                                base=project.base_branch)
    remote = seat.host != machine["accounts"].get("local_host", "local")
    return launch_worker(
        orca, accounts, machine, seat, run=run, worktree=path,
        brief=worker_brief(project, info, restarted=action.kind == "restart",
                           remote_worktree=path if remote else None, tracking_url=tracking_url),
        title=f"#{info.issue} coder", request=key,
    )


def start(tracking, orca, accounts, project, info, seat, action, *, run, machine):
    # The claim is the card's Agent text naming the claim token and seat; Status leaves Todo only after the
    # lease opens, so a crash in between reruns this start on the same seat and Orca request key.
    tracking.write_card(project.repository, action.issue, "agent", claim_text(seat))
    tracking.write_card(project.repository, action.issue, "stage", "Coding")
    remote = seat.host != machine["accounts"].get("local_host", "local")
    try:
        session = start_worker(orca, accounts, project, info, seat, action, request_key(project, action, seat=seat),
                               run=run, machine=machine, tracking_url=tracking.url if remote else None)
    except SignInRefused:
        tracking.write_card(project.repository, action.issue, "agent", None)
        raise
    with open_project(project.database) as store:
        try:
            store.open_lease(action.issue, "coder", repository=project.repository, stage="Coding",
                             session=session)
        except LeaseExists:
            pass
    write_lease_card(tracking, project, action.issue, session.route)


def write_lease_card(tracking, project, issue, route):
    """Show the lease's route and In Progress; the loop repeats it while a leased ticket's card is in Todo."""
    tracking.write_card(project.repository, issue, "agent", route)
    tracking.write_card(project.repository, issue, "status", "In Progress")


def restart(orca, old_orca, accounts, project, info, seat, action, lease, *, run, machine, now=time, tracking_url=None):
    """Read the dead screen once, hold a limited account, then start a fresh coder in the same worktree.

    old_orca is None when the dead session's host is down: its screen cannot be read nor its worker stopped.
    """
    old = lease.session
    stopped = screen_stop(old_orca, lease) if old_orca is not None else None
    if stopped == SIGN_IN_REQUIRED:
        accounts.record_sign_in_hold(account_key(old), now=now())
        if account_key(seat) == account_key(old):
            raise SignInRefused(SIGN_IN_REQUIRED)
    elif stopped:
        for account in accounts.list_accounts():
            if (account.key.host, account.key.agent, account.key.account) == (
                    old.host, old.route.split("/")[0], old.account):
                # shortcut: holds one hour; read the reset time from the screen when providers print one reliably.
                hold_for_quota(accounts, account.key, resets_at=now() + QUOTA_HOLD)
                if (seat.host, seat.account, seat.route.split("/")[0]) == (
                        account.key.host, account.key.account, account.key.agent):
                    raise RuntimeError("the chosen account just reached its limit; the retry picks another")
    session = start_worker(orca, accounts, project, info, seat, action, request_key(project, action, lease=lease),
                           run=run, machine=machine, tracking_url=tracking_url)
    with open_project(project.database) as store:
        transferred = store.restart_session(lease, session)
        already_accepted = not transferred and any(
            row.issue == lease.issue and row.role == lease.role and row.session == session for row in store.list_leases()
        )
    if not transferred and not already_accepted:
        orca.stop_worker(session.dispatch, terminal=session.terminal)
        raise RuntimeError("the lease changed before the restart could finish")
    if old_orca is not None and old.dispatch != session.dispatch:
        try:
            old_orca.stop_worker(old.dispatch, terminal=old.terminal)
        except OrcaError:
            pass  # The replacement lease retains the old terminal for close-spawned.
    return session


def screen_stop(orca, lease):
    """Read the lease's last provider error, if the screen is available."""
    try:
        screen = "\n".join(orca.read_tail(lease.session.terminal, lines=LIMIT_LINES))
    except Exception:  # an unreadable screen supplies no provider error
        return None
    if sign_in_refused(screen, screen=True):
        return SIGN_IN_REQUIRED
    return "usage-limit stop on the session" if LIMIT_SCREEN.search(screen) else None


def account_key(session):
    return AccountKey(session.host, session.route.split("/")[0], session.account)


def switch_reason(orca, store, lease, account, now, *, dead):
    reason = account and account_limit(account, lease.session.route, now)
    dispatch = lease.session.dispatch
    if store.check_state(f"sign_in:{dispatch}")["result"]:
        stopped = SIGN_IN_REQUIRED
    else:
        stopped = screen_stop(orca, lease) if not reason and not dead else None
    if stopped == SIGN_IN_REQUIRED:
        store.record_sign_in_hold(account_key(lease.session), now=now)
        return stopped
    if stopped and account:
        hold_for_quota(store, account.key, resets_at=now + QUOTA_HOLD, now=now)
    return (reason or stopped) if not dead or reason == SIGN_IN_REQUIRED else None


def pr_mid_merge(repository, branch):
    """True while the branch's PR has a merge queued, or when gh cannot say; a half-finished merge is never cut."""
    try:
        done = gh(["pr", "view", branch, "-R", repository, "--json", "state,autoMergeRequest"], None)
        view = json.loads(done.stdout)
    except (GitHubError, ValueError):
        return True
    return done.returncode != 0 or (view.get("state") == "OPEN" and bool(view.get("autoMergeRequest")))


def record_switch(accounts, project, lease, reason, seat, now, *, local):
    """Record an account switch on the lease's check record and in the ticket's progress file, before the restart."""
    accounts.record_check(f"switch:{project.repository}#{lease.issue}", {
        "checked_at": now, "from": lease.session.account, "reason": reason, "to": seat.account, "route": seat.route})
    progress = project.root / "roadmap" / "tickets" / str(lease.issue) / "progress.md"
    # shortcut: a remote host's progress file is not reachable from here; the check record above still names the switch.
    if local and progress.parent.is_dir():
        with progress.open("a", encoding="utf-8") as file:
            file.write(f"\n- Account switch: {lease.session.account} -> {seat.account} ({reason}); "
                       f"restarted in this worktree on {seat.route}.\n")


def prompt(orca, project, action, lease):
    orca.send_text(lease.session.terminal, "Your lease is ten minutes old: run fleet lease update now.")
    with open_project(project.database) as store:
        store.mark_prompted(action.issue, action.role)


def tell_to_hand_off(orca, lease, reason):
    orca.send_text(lease.session.terminal, (
        f"Account over its usage threshold ({reason}); it keeps only its oldest session. Finish your current step, "
        "write a handoff with /handoff, then run fleet handoff --file <that handoff>. If it prints waiting:, do no "
        "more work and end your turn: the loop texts you again when a seat frees, and you still answer its "
        "lease prompts with fleet lease update."))


def tell_to_resume(orca, lease):
    orca.send_text(lease.session.terminal, (
        "Your account no longer has to give up this session: carry on working on your ticket."))


def tell_to_write_handoff(orca, lease, reason):
    # Relative to FLEET_PROJECT, which the brief sets to the root the restart brief reads from on either host.
    orca.send_text(lease.session.terminal, (
        f"Account near its limit ({reason}): write your handoff with /handoff to "
        f"{handoff_path('', lease.issue, lease.role)} in your FLEET_PROJECT folder now, then keep working until the "
        "limit stops you. The session that restarts the ticket continues from it."))
