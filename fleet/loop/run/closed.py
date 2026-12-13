from functools import partial

from fleet.finish import finish_card, finish_card_changes, merged
from fleet.finish.cleanup import clean_worktrees, worktree_leftovers
from fleet.finish.owned import clean_owned
from fleet.loop.decide import decide, release_reason
from fleet.loop.issue import decision_issue, issue_state
from fleet.loop.run import landing, parking, rounds as coding_rounds
from fleet.loop.run.advisor import advisor_lock
from fleet.loop.run.inputs import TrackingError, read_ticket
from fleet.loop.run.outcomes import settle_closes
from fleet.loop.run.release import release
from fleet.orca import OrcaError
from fleet.store import forget_coder_sessions, open_project, session_issues
from fleet.store.releases import release_fence


def matching_merge(project, state, pull, *, default_base=None):
    head, base = pull.get("head") or {}, pull.get("base") or {}
    return ((head.get("ref"), head.get("sha")) == (state.branch, state.head_sha)
            and base.get("ref", default_base) == project.base_branch
            and ((head.get("repo") or {}).get("full_name") or "").casefold() == state.repository.casefold())


def open_pull(pull):
    return not merged(pull) and pull.get("state", "").lower() == "open"


def closed_flags(rows, states, opened):
    sampled = {row["number"]: row for row in rows}
    flags = []
    for number, state in states.items():
        row = sampled.get(number)
        if row and row.get("state") != "closed":
            continue
        pull = (row or {}).get("pull_request") or {}
        pr = opened.get(state.key) or (open_pull(pull) and pull.get("number"))
        if pr:
            flags.append({"repository": state.repository, "issue": number, "tier": state.tier, "at": state.updated_at,
                          "condition": "landing", "reason": f"Issue #{number} is closed but PR #{pr} is open"})
    return flags


def check_closed(project, rows, leases, actions, jobs, tracking, orcas, down, pending, opened, log, *, accounts, rounds,
                 check_store):
    repo = project.repository
    closed = {row["number"] for row in rows if row.get("state") == "closed"}
    known = {row["number"] for row in rows}
    with open_project(project.database, accounts=accounts) as store:
        settle_closes(store, repo, rows, log)
        forget_coder_sessions(store, closed)
        unseen = session_issues(store) - known
        resources = store.owned()
        owned = {item.issue for item in resources}
        recorded = {item.issue for item in resources if item.kind == "pr"}
    candidates = {action.issue for action in actions if action.issue in closed}
    candidates.update((rounds.keys() | recorded) - (known - closed))
    candidates.update(lease.issue for lease in leases if lease.issue not in known)
    candidates.update(recorded & (known - closed) - rounds.keys() - {lease.issue for lease in leases})
    candidates.update(row["number"] for row in rows if row["number"] in closed and needs_finish(row))
    candidates.update(number for repository, number in pending.copy() if repository == repo)
    candidates.update(unseen)
    candidates.update(row["number"] for row in rows if row["number"] in owned & closed
                      and merged(row.get("pull_request") or {}))
    records = []
    for number in sorted(candidates):
        key = (repo, "closed", number)
        work = partial(reconcile, project, number, jobs, tracking, orcas, down, pending, opened, log,
                       accounts=accounts, check_store=check_store)
        state = "started" if jobs.submit(key, work) else jobs.state(key)
        for action in actions:
            if action.issue == number and number in closed:
                records.append({"repository": repo, "issue": number, "role": action.role,
                                "kind": action.kind, "attempt": action.attempt, "tier": action.tier,
                                "state": state})
    return closed, records


def reconcile(project, number, jobs, tracking, orcas, down, pending, opened, log, *, accounts, check_store):
    repo = project.repository
    key = (repo, number)
    if issue_state(tracking, repo, number) != "closed":
        opened.pop(key, None)
        pending.pop(key, None)
        settled_cleanup(project, number, tracking, orcas, down, log, accounts=accounts)
        return
    with advisor_lock(repo, number):
        row = decision_issue(tracking, repo, number)
        if row.get("state") != "closed":
            opened.pop(key, None)
            pending.pop(key, None)
            return
        with open_project(project.database, accounts=accounts) as store:
            settle_closes(store, repo, [row], log)
            leases = {lease.role: lease for lease in store.list_leases() if lease.issue == number}
            round_state = store.ticket_round(repo, number)
            resources = store.owned(number)
            parked = store.parked_coder(number)
            owned = bool(resources)
            owned_worktrees = any(resource.kind in ("worktree", "pr") for resource in resources)
        retrying = round_state and any(jobs.state(key) == "running" for key in (
            (repo, "ci_retry", number, "coder", round_state.ci_rounds),
            (repo, "landing_retry", number, "coder", round_state.ci_rounds),
            (repo, "fix_round", number, "coder", round_state.fix_rounds),
            (repo, coding_rounds.RESUME, number, "coder", 0),
            (repo, "review", number, "reviewer", round_state.fix_rounds)))
        if retrying or jobs.state((repo, "start", number, "coder", 0)) == "running" or any(
            jobs.state((repo, "restart", number, lease.role, lease.restarts + 1)) == "running"
            for lease in leases.values()
        ):
            pending.setdefault(key, set(project.hosts))
            return
        registered = {entry.identity for entry in resources if entry.kind == "pr"}
        linked = row.get("pull_request") or {}
        if not (leases or round_state or key in pending or needs_finish(row)
                or owned and merged(linked) or registered or parked):
            with open_project(project.database, accounts=accounts) as store:
                forget_coder_sessions(store, [number])
            return
        hosts = pending.setdefault(key, set(project.hosts))
        ticket, _ = read_ticket(row)
        for action in decide([ticket], leases.values(), 0):
            lease = leases[action.role]
            with release_fence(project.database, lease, release_reason(ticket)) as admitted:
                if admitted:
                    release(orcas[lease.session.host], project, lease, accounts=accounts, check_store=check_store)
        with open_project(project.database, accounts=accounts) as store:
            if any(lease.issue == number for lease in store.list_leases()):
                return
            forget_coder_sessions(store, [number])
        pull = merged_receipt(project, tracking, linked, registered, round_state)
        if open_pull(pull):
            if round_state:
                opened[key] = pull["number"]
            pending.pop(key, None)
            return
        opened.pop(key, None)
        if round_state and merged(pull) and round_state.state in landing.LANDING_STATES:
            if not pull.get("head"):
                pull = tracking.pulls(repo).get(str(pull["number"]), pull)
            if not merged(pull) or not matching_merge(project, round_state, pull, default_base=project.base_branch):
                raise TrackingError("merged PR does not match the landing round")
        with open_project(project.database, accounts=accounts) as store:
            if round_state and merged(pull) and not store.settle_merged(round_state, pull["number"]):
                return
            if parked and store.parked_coder(number) == parked and not ("coder" in leases and parked.wake_request):
                host = parked.session.host
                if host in down() or host not in orcas:
                    return
                parking.close(store, orcas[host], parked, database=project.database, accounts=check_store)
                store.forget_parked_coder(parked)
        if merged(pull):
            try:
                finish_closed(project, row, pull, tracking, orcas, down(), hosts, log, owned=owned, owned_worktrees=owned_worktrees)
            except TrackingError as error:
                log(f"fleet loop: {repo}#{number}: {error}")
                raise
        else:
            with open_project(project.database, accounts=accounts) as store:
                store.forget_ticket_round(repo, number)
        pending.pop(key, None)


def merged_receipt(project, tracking, pull, registered, round_state):
    if not registered:
        return pull
    candidates = [item for number, item in tracking.pulls(project.repository).items() if str(number) in registered]
    landed = [candidate for candidate in candidates if merged(candidate)]
    if merged(pull) and str(pull["number"]) in registered and all(str(item.get("number")) != str(pull["number"]) for item in landed):
        landed.append(pull)
    if landed:
        return next((item for item in landed if round_state and matching_merge(
            project, round_state, item, default_base=project.base_branch)), landed[0])
    if opened := next((item for item in candidates if open_pull(item)), None):
        return opened
    if open_pull(pull) and str(pull["number"]) in registered:
        return pull
    if len(candidates) < len(registered) or any(item.get("state", "").lower() != "closed" for item in candidates):
        raise TrackingError("waiting for the final state of a recorded pull request")
    return {}


def settled_cleanup(project, number, tracking, orcas, down, log, *, accounts):
    repo = project.repository
    with advisor_lock(repo, number), open_project(project.database, accounts=accounts) as store:
        if store.ticket_round(repo, number) or any(lease.issue == number for lease in store.list_leases()):
            return
        registered = {resource.identity for resource in store.owned(number) if resource.kind == "pr"}
        pull = next((item for identity, item in tracking.pulls(repo).items()
                     if str(identity) in registered and merged(item)), None)
        if pull:
            clean_settled(project, {"number": number}, pull, tracking, orcas, down(), log, store)


def clean_settled(project, row, pull, tracking, orcas, down, log, store):
    number = row["number"]
    try:
        finish_closed(project, row, pull, tracking, orcas, down, set(project.hosts), log, owned=True, owned_worktrees=True)
    except (OrcaError, TrackingError) as error:
        log(f"fleet loop: {project.repository}#{number}: {error}")
        return
    if (parked := store.parked_coder(number)) and not any(
            resource.kind == "terminal" and resource.identity == parked.session.terminal for resource in store.owned(number)):
        store.forget_parked_coder(parked)


def needs_finish(row):
    card = row.get("card")
    return card is not None and merged(row.get("pull_request") or {}) and any(finish_card_changes(card))


def finish_closed(project, row, pull, tracking, orcas, down, hosts, log, *, owned=False, owned_worktrees=False):
    repo, number = project.repository, row["number"]
    if (card := row.get("card")) is not None:
        finish_card(partial(tracking.write_card, repo, number), card)
    linked_repo = (pull.get("repository") or {}).get("nameWithOwner")
    if linked_repo and linked_repo.casefold() != repo.casefold():
        hosts.clear()
    if owned and hosts:
        selected = tracking.pulls(repo).get(str(pull["number"]), pull)
        results = clean_owned(project, number, selected, orcas, down, act=True)
        for message, _ in results:
            log(f"fleet loop: {repo}#{number}: {message}")
        if any(failed for _, failed in results):
            raise OrcaError(f"owned resource cleanup pending for {repo}#{number}")
        if owned_worktrees:
            hosts.clear()
    if hosts:
        finish_worktrees(repo, number, pull, tracking, orcas, down, hosts, log)
    if hosts:
        raise OrcaError(f"merged worktree cleanup pending for {repo}#{number}")


def finish_worktrees(repo, number, pull, tracking, orcas, down, hosts, log):
    pull = tracking.pulls(repo).get(str(pull["number"]), pull)
    head = pull.get("head") or {}
    branch = head.get("ref")
    if not branch or not head.get("sha"):
        raise TrackingError(f"tracking has no merged pull request head for {repo}#{number}")
    heads = tracking.heads(repo)
    for host in sorted(hosts):
        if host in down:
            log(f"fleet loop: {repo}#{number}: worktree cleanup waiting for {host}")
            continue
        orca = orcas[host]
        try:
            found = worktree_leftovers(orca, repo, [pull], heads, branch)
        except OrcaError as error:
            log(f"fleet loop: {repo}#{number}: worktree list failed on {host}: {error}")
            continue
        retry = False
        for row, (message, failed) in zip(found, clean_worktrees(orca, found, act=True), strict=True):
            log(f"fleet loop: {repo}#{number}: {message}")
            retry |= row["proven"] and failed
        if not retry:
            hosts.remove(host)
