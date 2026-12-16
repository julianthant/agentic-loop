from functools import partial

from fleet.finish import finish_card, finish_card_changes, merged
from fleet.finish.cleanup import clean_worktrees, worktree_leftovers
from fleet.finish.owned import clean_owned
from fleet.loop.decide import decide, release_reason
from fleet.loop.issue import decision_issue, issue_state
from fleet.loop.run import parking, rounds as coding_rounds
from fleet.loop.run._receipt import MISMATCH, receipt_candidates, resolve_receipt, settle_merged
from fleet.loop.run.advisor import advisor_lock
from fleet.loop.run.closed_resources import RETRY_INTERVAL, cleanup_attempt, cleanup_flags, finished, forget_absent
from fleet.loop.run.inputs import TrackingError, read_ticket
from fleet.loop.run.outcomes import settle_closes
from fleet.loop.run.release import release, requeue_card
from fleet.orca import OrcaError
from fleet.store import forget_coder_sessions, open_project, session_issues
from fleet.store.releases import release_fence


def closed_flags(project, rows, states, opened, store, jobs, reasons):
    sampled = {row["number"]: row for row in rows}
    flags, unprobed = cleanup_flags(store, project.repository, states, sampled, jobs, reasons)
    for number, state in states.items():
        row = sampled.get(number)
        if row and row.get("state") != "closed":
            continue
        linked = (row or {}).get("pull_request")
        pulls = opened.get(state.key, [linked] if linked else [])
        action, pull = resolve_receipt(state, pulls, default_base=project.base_branch)
        if action == "open":
            reason = f"Issue #{number} is closed but PR #{pull['number']} is open"
        elif action == "mismatch" and state.blocked == MISMATCH:
            reason = MISMATCH
        else:
            continue
        flags.append({"repository": state.repository, "issue": number, "tier": state.tier, "at": state.updated_at,
                      "condition": "landing", "reason": reason})
    return flags, unprobed


def check_closed(project, rows, leases, actions, jobs, tracking, orcas, down, pending, opened, log, *, reasons, accounts, rounds,
                 check_store, now):
    repo = project.repository
    closed = {row["number"] for row in rows if row.get("state") == "closed"}
    known = {row["number"] for row in rows}
    with open_project(project.database, accounts=accounts) as store:
        settle_closes(store, repo, rows, log)
        forget_coder_sessions(store, closed)
        unseen = session_issues(store) - known
        retries = store.cleanup_retries()
        resources = store.owned()
        owned = {item.issue for item in resources}
        recorded = {item.issue for item in resources if item.kind == "pr"}
    candidates = {action.issue for action in actions if action.issue in closed}
    candidates.update((rounds.keys() | owned) - (known - closed))
    candidates.update(lease.issue for lease in leases if lease.issue not in known)
    candidates.update(recorded & (known - closed) - rounds.keys() - {lease.issue for lease in leases})
    candidates.update(row["number"] for row in rows if row["number"] in closed and needs_finish(row))
    candidates.update(number for repository, number in pending.copy() if repository == repo)
    candidates.update(number for number, state in rounds.items() if state.blocked == MISMATCH)
    candidates.update(unseen)
    candidates.update(retries)
    active = rounds.keys() | {lease.issue for lease in leases} | (known - closed)
    candidates.difference_update(number for number, retry in retries.items()
                                 if number not in active
                                 and now < retry["attempted"] + RETRY_INTERVAL)
    records = []
    for number in sorted(candidates):
        key = (repo, "closed", number)
        work = partial(reconcile, project, number, jobs, tracking, orcas, down, pending, opened, log,
                       accounts=accounts, check_store=check_store, now=now, retry=number in retries, reasons=reasons)
        state = "started" if jobs.submit(key, work) else jobs.state(key)
        for action in actions:
            if action.issue == number and number in closed:
                records.append({"repository": repo, "issue": number, "role": action.role,
                                "kind": action.kind, "attempt": action.attempt, "tier": action.tier,
                                "state": state})
    return closed, records


def reconcile(project, number, jobs, tracking, orcas, down, pending, opened, log, *, accounts, check_store, now, retry, reasons):
    repo = project.repository
    key = (repo, number)

    def reopened():
        reasons.pop(key, None)
        opened.pop(key, None)
        pending.pop(key, None)
        if retry:
            with open_project(project.database) as store:
                store.clear_cleanup(number)

    if issue_state(tracking, repo, number) != "closed":
        reopened()
        settled_cleanup(project, number, tracking, orcas, down, log, accounts=accounts)
        return
    with advisor_lock(repo, number), cleanup_attempt(project, number, reasons) as kept:
        row = decision_issue(tracking, repo, number)
        if row.get("state") != "closed":
            reopened()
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
        if not (leases or round_state or key in pending or needs_finish(row) or owned or parked):
            with open_project(project.database, accounts=accounts) as store:
                forget_coder_sessions(store, [number])
            return
        use_link = round_state or not registered
        hosts = pending.setdefault(key, set(project.hosts))
        ticket, info = read_ticket(row)
        for action in decide([ticket], leases.values(), 0):
            lease = leases[action.role]
            with release_fence(project.database, lease, release_reason(ticket)) as admitted:
                if admitted:
                    release(orcas[lease.session.host], project, lease, accounts=accounts, check_store=check_store)
        with open_project(project.database, accounts=accounts) as store:
            if any(lease.issue == number for lease in store.list_leases()):
                return
            forget_coder_sessions(store, [number])
            if not round_state and owned and not leases:
                store.attempt_cleanup(number, ticket.tier, now)
        pulls = receipt_candidates(tracking, repo, registered, linked if use_link else None)
        missing = registered - {str(item["number"]) for item in pulls}
        action, pull = resolve_receipt(round_state, pulls, default_base=project.base_branch, root=project.root)
        pulls.extend(ref for ref in row.get("pull_requests") or ()
                     if str(ref["number"]) in missing and finished(ref)
                     and (ref.get("repository") or {}).get("nameWithOwner", "").casefold() == repo.casefold()
                     and (not round_state or ref["state"].lower() == "closed"))
        if action == "settle" and not (round_state or leases) and registered and all(item.kind == "pr" for item in resources):
            action = "none"
        if owned and not (round_state or registered) and action == "settle":
            branches = {item.identity for item in resources if item.kind in ("remote_branch", "local_branch")}
            branches.update(item.detail for item in resources if item.kind == "worktree")
            head = pull.get("head") or {}
            branch = head.get("ref")
            source = (head.get("repo") or {}).get("full_name") or ""
            if (branch or not leases) and (branch not in (branches or {info.branch}) or source.casefold() != repo.casefold()):
                action = "none"
        if leases and action != "settle":
            try:
                requeue_card(tracking, repo, number, row)
            except TrackingError as error:
                log(f"fleet loop: {repo}#{number}: card requeue failed: {error}")
        if round_state and action in ("open", "mismatch"):
            opened[key] = pulls
        else:
            opened.pop(key, None)
        if action == "mismatch":
            if round_state.blocked != MISMATCH:
                with open_project(project.database, accounts=accounts) as store:
                    store.hold_round(round_state, MISMATCH, replace=round_state.blocked)
            return
        if action == "open" and (round_state or registered or leases):
            kept.update({item: f"PR #{pull['number']} is open" for item in resources})
            pending.pop(key, None)
            return
        if round_state and action == "none" and registered - {
                str(item["number"]) for item in pulls if item.get("state", "").lower() == "closed"}:
            raise TrackingError("waiting for the final state of a recorded pull request")
        with open_project(project.database, accounts=accounts) as store:
            if round_state and action == "settle":
                if not settle_merged(store, round_state, pull):
                    return
                owned = True
            if parked and store.parked_coder(number) == parked and not ("coder" in leases and parked.wake_request):
                host = parked.session.host
                if host in down() or host not in orcas:
                    kept.update({item: f"parked coder host {host} is unavailable" for item in store.owned(number)})
                    return
                parking.close(store, orcas[host], parked, database=project.database, accounts=check_store)
                store.forget_parked_coder(parked)
        if action == "settle":
            try:
                finish_closed(project, row, pull, tracking, orcas, down(), hosts, log, owned=owned,
                              owned_worktrees=owned_worktrees, reasons=kept)
            except TrackingError as error:
                log(f"fleet loop: {repo}#{number}: {error}")
                raise
        else:
            if owned and needs_finish(row):
                finish_card(partial(tracking.write_card, repo, number), row["card"])
            with open_project(project.database, accounts=accounts) as store:
                store.forget_ticket_round(repo, number)
                if owned:
                    if round_state or leases:
                        store.attempt_cleanup(number, ticket.tier, now)
                    forget_absent(store, project, row, pulls, tracking, orcas, down(), log, kept)
        if not kept:
            reasons.pop(key, None)
        pending.pop(key, None)


def settled_cleanup(project, number, tracking, orcas, down, log, *, accounts):
    repo = project.repository
    with advisor_lock(repo, number), open_project(project.database, accounts=accounts) as store:
        state = store.ticket_round(repo, number)
        if (state and state.blocked != MISMATCH) or any(lease.issue == number for lease in store.list_leases()):
            return
        registered = {resource.identity for resource in store.owned(number) if resource.kind == "pr"}
        linked = decision_issue(tracking, repo, number).get("pull_request") if state else None
        pulls = receipt_candidates(tracking, repo, registered, linked)
        action, pull = resolve_receipt(state, pulls, default_base=project.base_branch, require_base=True, root=project.root)
        if action == "settle" and (not state or settle_merged(store, state, pull)):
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


def finish_closed(project, row, pull, tracking, orcas, down, hosts, log, *, owned=False, owned_worktrees=False, reasons=None):
    repo, number = project.repository, row["number"]
    if (card := row.get("card")) is not None:
        finish_card(partial(tracking.write_card, repo, number), card)
    linked_repo = (pull.get("repository") or {}).get("nameWithOwner")
    if linked_repo and linked_repo.casefold() != repo.casefold():
        hosts.clear()
    if owned and hosts:
        selected = tracking.pulls(repo).get(str(pull["number"]), pull)
        with open_project(project.database) as store:
            proof = next((item for item in store.owned(number) if item.kind == "pr"
                          and item.identity == str(pull["number"]) and item.detail and item.head), None)
        if proof:
            selected = {**selected, "head": {**(selected.get("head") or {}), "ref": proof.detail, "sha": proof.head}}
            owned_worktrees = True
        results = clean_owned(project, number, selected, orcas, down, act=True, reasons=reasons)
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
