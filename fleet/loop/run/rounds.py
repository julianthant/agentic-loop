import json
from functools import partial
from pathlib import Path

from fleet.github.client import GitHubError
from fleet.loop.decide import DEAD_AGE, Action, held_or_nonwork
from fleet.loop.escalation import RED, has_ci_reset, has_fix_reset, timestamp
from fleet.loop.issue import decision_issue
from fleet.loop.run import actions, gates, landing, parking, settlement
from fleet.loop.run._dependency_wait import blockers, stale_wait
from fleet.loop.run.advisor import advisor_lock
from fleet.loop.run.conflicts import BASE_CONFLICT, conflict_notes, route_conflict
from fleet.loop.run.custody import (conflict_launch, note_worker_refusal, replacement_lock,
                                    stop_confirmed, stop_reserved_worker, track_launch_hold, worker_request)
from fleet.loop.run.inputs import TrackingError, failed_run_jobs, read_ticket
from fleet.orca import OrcaError
from fleet.store import lease_occupied, open_project
from fleet.store.errors import StoreError
from fleet.store.tickets import PUBLISHING, moved
from fleet.store.verdicts import VERDICT_STAGE

ROUND_LIMIT = 3
FIX_LIMIT = 3
IDLE_ROUND_SECONDS = 15 * 60
METADATA_CHECK = "PR metadata"
BASE_WAIT = "Waiting on: base"
RESUME = "resume_blocked"
ROUND_KINDS = frozenset({"ci_retry", "fix_round", "review", "landing_retry", RESUME})


def blocker_states(loop, repository, states, snapshots):
    refs = set().union(*(blockers(state) for state in states.values()))
    evidence = {ref: snapshots[ref] for ref in refs & snapshots.keys()}
    samples = loop._blocker_samples.get(repository, {})
    if missing := refs - evidence.keys():
        evidence.update({ref: samples[ref] for ref in missing & samples.keys()})
        loop.jobs.submit(("round blockers", repository), partial(sample_blockers, loop, repository, missing))
    else:
        loop._blocker_samples.pop(repository, None)
    return evidence

def sample_blockers(loop, repository, refs):
    samples = {}
    for ref in sorted(refs):
        try:
            samples[ref] = fresh_blocker_state(loop, ref)
        except TrackingError:
            samples[ref] = None
    loop._blocker_samples[repository] = samples


def fresh_blocker_state(loop, ref):
    repo, number = ref
    registered = next((project.repository for project in loop.projects if project.repository.casefold() == repo), repo)
    return decision_issue(loop.tracking, registered, number).get("state")


def plan(tickets, states, leases, now=0, answered=frozenset(), recoverable=frozenset(), *, evidence=None):
    leased = {lease.issue for lease in leases}
    coding = {lease.issue for lease in leases if lease.role == "coder" and not lease.exited}
    evidence = evidence or {}
    pending, planned, flags = [], [], []
    for issue, state in sorted(states.items()):
        ticket = tickets.get(issue)
        if ticket is None or not ticket.open:
            continue
        held = held_or_nonwork(ticket)
        if held and not (issue in recoverable and not held_or_nonwork(ticket, frozenset({issue}))):
            continue
        if state.blocked and issue in coding:
            flags.extend(stale_wait(state, evidence, ticket, True))
            continue
        if issue in leased and not state.blocked:
            dead = dead_reviewer(state, [lease for lease in leases if lease.issue == issue], now, issue in answered)
            if dead and not ticket.open_blockers:
                planned.append(Action("review", issue, "reviewer", state.fix_rounds, state.tier))
            elif state.state == "push" and now - state.updated_at > IDLE_ROUND_SECONDS:
                flags.append({"repository": state.repository, "issue": issue, "tier": state.tier, "at": state.updated_at,
                              "condition": "landing-round", "reason": "landing waits for the ticket's lease to end"})
            continue
        if held:
            continue
        reason, condition = state.blocked, "ci-round"
        if refs := blockers(state):
            unresolved = [f"{repo}#{number}" for repo, number in sorted(refs & evidence.keys())
                          if evidence[repo, number] not in ("open", "closed")]
            if unresolved:
                reason += " (unresolved: " + ", ".join(unresolved) + ")"
            elif ticket.open_blockers or any(evidence.get(ref) != "closed" for ref in refs) or issue in leased:
                flags.extend(stale_wait(state, evidence, ticket, issue in leased))
                continue
            elif state.resume_rounds >= ROUND_LIMIT:
                reason = f"stuck after {state.resume_rounds} dependency resumes: {reason}"
            else:
                planned.append(Action(RESUME, issue, "coder", 0, state.tier))
                continue
        gate_hold = bool(reason and reason.startswith(gates.GATE_PENDING))
        if gate_hold and gates.handed_back_at(state) is None:
            reason = None
        if state.state == "push" and not reason and ticket.open_blockers:
            reason = "landing waits for " + ", ".join(f"#{number}" for number in ticket.open_blockers)
            condition = "landing-round"
        if base_wait(state):
            pending.append(state)
            continue
        if state.state == "ci_pending" or state.state in landing.LANDING_STATES and (not reason or gate_hold):
            if state.state == "ci_pending" or not ticket.open_blockers:
                pending.append(state)
            condition = "landing-gate" if gate_hold else condition
        elif conflicted(state):
            reason = None
            if issue not in leased and not ticket.open_blockers:
                planned.append(Action("ci_retry", issue, "coder", state.ci_rounds, state.tier))
        elif state.state in ("ci_failed", "landing_retry") and not reason:
            reason, condition, watch = parking.retry_action(state)
            if watch:
                pending.append(state)
            elif reason is None and not ticket.open_blockers:
                kind = state.state if state.state == "landing_retry" else "ci_retry"
                planned.append(Action(kind, issue, "coder", state.ci_rounds, state.tier))
        elif state.state == "ci_green" and not reason:
            if not state.coder_route:
                reason, condition = f"no recorded coder route for {state.head_sha[:7]}: choose its reviewer", "review"
            elif not ticket.open_blockers:
                planned.append(Action("review", issue, "reviewer", state.fix_rounds, state.tier))
        elif state.state == "fix" and not reason:
            if state.fix_rounds >= FIX_LIMIT:
                reason, condition = f"stuck: {state.fix_rounds} FIX rounds", "fix-round"
                pending.append(state)
            elif not ticket.open_blockers:
                planned.append(Action("fix_round", issue, "coder", state.fix_rounds, state.tier))
        elif not reason and issue not in leased and not ticket.open_blockers:
            age = now - state.updated_at
            if age > IDLE_ROUND_SECONDS:
                reason, condition = f"idle round: {state.state} for {int(age // 60)} min", "idle-round"
        if reason:
            flags.append({"repository": state.repository, "issue": issue, "tier": state.tier,
                          "condition": condition, "at": state.updated_at, "reason": reason})
    return pending, planned, flags


def conflicted(state):
    return state.state == "ci_failed" and state.blocked == BASE_CONFLICT


def dead_reviewer(state, leases, now, answered=False):
    if state.state != "reviewing" or len(leases) != 1:
        return None
    [lease] = leases
    if (lease.role, lease.commit) != ("reviewer", state.head_sha) or lease.stage == VERDICT_STAGE and not answered:
        return None
    return None if lease_occupied(lease.harness, lease.updated_at, now, DEAD_AGE) else lease


def watch_pending(loop, project, pending):
    down = loop._down()
    for state in pending:
        key = (state.repository, "round " + state.state, state.issue)
        if base_wait(state):
            work = resume_base_wait
        elif state.state in ("ci_failed", "landing_retry"):
            work = parking.pending_round(state)
        elif state.state == "fix":
            work = reset_fix_rounds
        elif state.state in landing.LANDING_STATES and not landing.host_unavailable(loop, project, state, down):
            key, work = landing.job_key(state), landing.advance
        else:
            continue
        report = {"repository": state.repository, "kind": key[1], "issue": state.issue, "role": "loop"}
        loop.jobs.submit(key, partial(work, loop, project, state), backoff=report, log=loop.log)


def reset_ci_rounds(loop, project, state):
    repo, issue = state.key
    row = decision_issue(loop.tracking, repo, issue, screen=partial(has_ci_reset, since=state.updated_at))
    if not has_ci_reset(row.get("comments") or [], state.updated_at):
        return
    notes = state.notes
    if state.state == "ci_failed" and notes is None:
        workflow = loop.tracking.task_workflow(repo)
        run = latest_run(loop.tracking.commit_runs(repo, state.head_sha).values(), state, workflow)
        if run and run.get("status") == "completed" and run.get("conclusion") in RED:
            notes = failed_jobs(loop.tracking, repo, state.head_sha, run)
    with open_project(project.database) as store:
        store.reset_round_ci_count(state, notes=notes)


def base_wait(state):
    return state.state == "landing_retry" and bool(state.blocked) and state.blocked.startswith(BASE_WAIT)


def base_wait_reason(base, checks):
    return f"{BASE_WAIT} {base} also fails {', '.join(checks)}. The round resumes when the base runs them green."


def check_conclusions(tracking, repo, branch, sha):
    runs = sorted((run for run in tracking.commit_runs(repo, sha).values()
                   if run.get("head_sha") == sha and run.get("head_branch") == branch
                   and run.get("event") != "pull_request"),
                  key=lambda run: (timestamp(run.get("created_at")), run.get("run_number") or 0, run.get("run_attempt") or 0))
    found = {}
    for run in runs:
        for job in tracking.jobs(repo, run["id"]):
            if job.get("status") == "completed":
                found[job["name"]] = job.get("conclusion")
    return found


def red_on_base(tracking, repo, branch, base, checks):
    if not base or not checks:
        return False
    found = check_conclusions(tracking, repo, branch, base)
    return all(found.get(name) in RED for name in checks)


def resume_base_wait(loop, project, state):
    checks = (json.loads(state.failure or "{}").get("base_red") or {}).get("checks")
    if not checks:
        return
    base = landing.base_head(project)
    found = check_conclusions(loop.tracking, state.repository, project.base_branch, base)
    if all(found.get(name) == "success" for name in checks):
        with open_project(project.database) as store:
            if store.match_unleased_round(state):
                store.hold_round(state, None, replace=state.blocked)


def reset_fix_rounds(loop, project, state):
    with open_project(project.database) as store:
        verdict = store.canonical_verdict(*state.key, state.head_sha)
    since = verdict.recorded_at if verdict else state.updated_at
    row = decision_issue(loop.tracking, *state.key, screen=partial(has_fix_reset, since=since))
    if has_fix_reset(row.get("comments") or [], since):
        with open_project(project.database) as store:
            store.reset_round_fix_count(state)


def latest_run(runs, state, workflow):
    if not workflow:
        return None
    return max(
        (run for run in runs if run.get("head_sha") == state.head_sha and run.get("head_branch") == state.branch
         and Path(run.get("path") or "").name == workflow),
        key=lambda run: (run.get("run_number") or 0, run.get("run_attempt") or 0, timestamp(run.get("created_at"))),
        default=None,
    )


def failure_record(state, base, pulls, **evidence):
    return json.dumps({"head": state.head_sha, "base": base, "pulls": pulls} | evidence)


def admitted_failure(state):
    failure = json.loads(state.failure) if state.failure else {}
    return failure if failure.get("admitted") else None


def stale_run(state, run):
    failure = admitted_failure(state)
    return bool(failure) and failure.get("run") == [run["id"], run.get("run_attempt")]


def stale_check(failure, row):
    return bool(failure) and row["name"] == METADATA_CHECK and row["bucket"] == "fail" and (
        0 < timestamp(row.get("completedAt")) <= failure["at"])


def metadata_failed_at(failures):
    times = [timestamp(at) for name, failed, at in failures if name == METADATA_CHECK and failed]
    if not failures or len(times) != len(failures) or min(times) <= 0:
        return None
    return max(times)


def check_ci(loop, project, state):
    with open_project(project.database) as store:
        if not store.match_unleased_round(state):
            return
        if not parking.owns_round(store, state) and not stop_confirmed(
                loop.orcas[state.host], loop.accounts, state.dispatch, state.terminal,
                host=state.host, handoff=(project.database, state)):
            raise OrcaError("waiting for the coder that handed off CI to stop")
    repo, sha = state.repository, state.head_sha
    workflow = loop.tracking.task_workflow(repo)
    run = latest_run(loop.tracking.commit_runs(repo, sha).values(), state, workflow)
    if workflow and (routed := route_conflict(loop, project, state)):
        return routed
    if not run or run.get("status") != "completed" or stale_run(state, run):
        return state
    conclusion = run.get("conclusion")
    notes = blocked = failure = None
    if conclusion != "success" and conclusion not in RED:
        reference = run.get("html_url") or f"Actions run {run['id']}"
        blocked = f"Task CI ended with {conclusion or 'no conclusion'} ({reference}). Resolve CI and requeue the ticket."
    elif conclusion in RED and state.ci_rounds + 1 < ROUND_LIMIT:
        notes = failed_jobs(loop.tracking, repo, sha, run)
        current = latest_run(loop.tracking.commit_runs(repo, sha).values(), state, workflow)
        if current != run:
            return state
    if conclusion in RED:
        pulls = [pull["number"] for pull in run.get("pull_requests") or []
                 if (pull.get("base") or {}).get("ref") == project.base_branch]
        failure = failure_record(state, project.base_branch, pulls, run=[run["id"], run.get("run_attempt")])
    with open_project(project.database) as store:
        if store.settle_round_ci(state, "ci_green" if conclusion == "success" else "ci_failed",
                                 notes=notes, blocked=blocked, failure=failure):
            return store.ticket_round(*state.key)


def reconcile_round(loop, project, state, watch_ci):
    try:
        with replacement_lock(project.database, state.issue, "reviewer", blocking=False):
            if watch_ci:
                try:
                    state = check_ci(loop, project, state)
                except (GitHubError, OrcaError, StoreError, TrackingError) as error:
                    loop.log(f"fleet loop: #{state.issue} CI: {error}")
            if state is None or state.state not in PUBLISHING:
                return "conflict" if state and conflicted(state) else None
            return settlement.reconcile_unleased(loop, project, state)
    except BlockingIOError:
        return
    except (GitHubError, StoreError, TrackingError) as error:
        loop.log(f"fleet loop: #{state.issue} verdict reconciliation: {error}")


def failed_jobs(tracking, repo, sha, run):
    lines = [run.get("html_url") or f"Actions run {run['id']}"]
    for job in failed_run_jobs(tracking, repo, sha, run["id"]):
        if job.get("error") and not job["errors"]:
            raise TrackingError(f"CI errors unavailable for {job['name']}")
        lines.extend((f"{job['name']}:", *job["errors"]))
    return "\n".join(lines)


def request_key(state, replacing=None):
    target = f"fleet:{state.repository}#{state.issue}"
    if state.state == "coding" and state.blocked:
        return f"{target}:resume:{state.dispatch}:{state.updated_at}"
    if state.state in ("ci_green", "reviewing"):
        after = f":after:{replacing}" if replacing else ""
        return f"{target}:loop-review:{state.head_sha}:{state.fix_rounds}{after}"
    if state.state == "landing_retry":
        return f"{target}:landing:{state.dispatch}:{state.head_sha}:{state.updated_at}"
    if state.state == "fix":
        return f"{target}:fix-round:{state.dispatch}:{state.head_sha}:{state.fix_rounds}"
    return f"{target}:ci-retry:{state.dispatch}:{state.head_sha}:{state.ci_rounds}"


def start(loop, project, seat, action, state, parked=None):
    repo, issue = state.key
    ticket, current_info = read_ticket(row := decision_issue(loop.tracking, repo, issue), loop.machine["tiers"])
    if not ticket.open or held_or_nonwork(ticket) or ticket.open_blockers or current_info.branch != state.branch:
        return
    with open_project(project.database) as store:
        if (not store.match_unleased_round(state) or not current_head(store, state) or
                (state := parking.prepare_dispatch(loop, store, state, current_info.gate, row)) is None):
            return
        if action.kind == RESUME:
            if not (refs := blockers(state)) or any(fresh_blocker_state(loop, ref) != "closed" for ref in sorted(refs)):
                return
            with replacement_lock(project.database, issue, "coder"):
                if not stop_confirmed(loop.orcas[state.host], loop.accounts, state.dispatch, state.terminal, host=state.host, owner=None):
                    raise OrcaError("waiting for the coder that parked on a dependency to stop")
    request = request_key(state)
    if conflicted(state):
        kind, found = conflict_launch(loop, project, state, request)
        track_launch_hold(loop, kind, request, (repo, issue), state.tier)
        if kind == "accepted":
            if found:
                reconcile_card(loop.tracking, project, issue, found)
            return "recovered" if found else "waiting: the recovered launch was not leased"
        notes = conflict_notes(loop, project, state)
        with open_project(project.database) as store:
            if kind == "unresolved":
                return "waiting: the launch receipt does not prove the coder is unissued"
            if notes is None:
                if kind == "unissued":
                    note_worker_refusal(loop.accounts, request, worker_request(loop.accounts, request))
                store.retire_round_conflict(state)
                return "waiting: no open pull request into the base still conflicts"
            if (state := store.refresh_round_notes(state, notes)) is None:
                return
    if parked is not None:
        managed = parked.session.route.startswith(actions.MANAGED_LEASE_ROUTES)
        if outcome := parking.wake_or_close(loop, project, state, request, current_head, managed=managed):
            return outcome
    if isinstance(seat, str):
        return seat
    session, base = actions.start_worker(
        loop.orcas[seat.host], loop.accounts, project, current_info, seat, action, request, run=loop.run_id,
        machine=loop.machine, round_state=state, before_reserve=partial(actions.admit_coder_start, loop, seat.host),
        tracking_url=None if seat.host == loop.local_host else loop.tracking.url)
    with advisor_lock(repo, issue):
        with open_project(project.database, accounts=loop.machine["accounts"]) as store:
            owned = current_head(store, state) and parking.bind_round(store, state, partial(
                store.open_round_lease, state, session, base=base, managed=session.route.startswith(actions.MANAGED_LEASE_ROUTES)))
            if owned and parked is not None:
                store.forget_parked_coder(parked)
    if not owned:
        stop_reserved_worker(loop.orcas[seat.host], loop.accounts, request, session.dispatch, session.terminal)
        raise OrcaError("the ticket changed before the coder round could be leased")
    reconcile_card(loop.tracking, project, issue, session)
    return f"started cold after {parking.age(parked, loop.clock())} seconds parked" if parked else "started"


def current_head(store, state):
    if state.state == "coding" and state.blocked and state.head_sha is None:
        return True
    head = settlement.fresh_head(state.repository, state.branch)
    if head is None:
        raise TrackingError(f"no fresh head for {state.branch}")
    if head != state.head_sha:
        store.hold_round(state, moved(state, head))
    return head == state.head_sha


def card_updates(ticket, info, lease):
    fields = (("stage", ticket.agent_state, lease.stage), ("agent", info.agent, lease.session.route),
              ("status", info.status, "In Progress"))
    return [(field, expected) for field, current, expected in fields if current != expected]


def reconcile_card(tracking, project, issue, session):
    repo = project.repository
    with advisor_lock(repo, issue):
        ticket, info = read_ticket(decision_issue(tracking, repo, issue))
        if not ticket.open or held_or_nonwork(ticket):
            return
        with open_project(project.database) as store:
            state = store.ticket_round(repo, issue)
            if state is None or state.state != "coding":
                return
            lease = next((row for row in store.list_leases()
                          if row.issue == issue and row.role == "coder" and row.session == session), None)
        if lease is not None:
            for field, value in card_updates(ticket, info, lease):
                tracking.write_card(repo, issue, field, value)
