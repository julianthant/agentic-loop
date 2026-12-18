from functools import partial

from fleet.github.landing import LandingGit, LandingPulls, conflicting, failure_reason
from fleet.loop.decide import approval, held_or_nonwork
from fleet.loop.escalation import RED, timestamp
from fleet.loop.run import batch_prepare, conflicts, gate_proof, landing_slot, landing_tracking, metadata, parking, rounds
from fleet.loop.run.advisor import advisor_lock
from fleet.loop.run.custody import exited, stop_confirmed
from fleet.loop.run.gates import (GATE_PENDING, gate_held, gate_record, gate_round_notes, handed_back_at,
                                  landing_ci_allowed, update_gate)
from fleet.loop.run.inputs import TrackingError, read_ticket
from fleet.loop.run.landing_checks import (METADATA_TIMEOUT, LandingWait as LandingWait, landing_metadata,
                                           metadata_pending, missing_metadata, retry_landing, retry_required_checks)
from fleet.loop.run.landing_git import prepare_push, remove_finder_files
from fleet.loop.run.landing_receipt import finish_merged as finish_merged
from fleet.loop.run.settlement import fresh_head
from fleet.orca.failure import TERMINAL_GONE, OrcaError
from fleet.orca.prune import checkout_path
from fleet.store import open_project
from fleet.store.tickets import moved

LANDING_STATES = frozenset({"push", "landing", "landing_check"})
NO_BASE = "no fresh base branch head for landing"


def job_key(state):
    return (state.repository, "round " + state.state, state.issue, state.head_sha, state.dispatch)


def host_unavailable(loop, project, state, down):
    return state.host not in project.hosts or state.host not in loop.orcas or state.host in down


def decision_reason(error, state):
    kind, _, detail = error.partition(": ")
    if kind == "LandingWait" or detail == NO_BASE:
        return detail
    if kind == "GitHubError":
        return failure_reason(detail)
    if kind == "TrackingError":
        return f"tracking did not supply fresh landing information: {detail}"
    if kind == "OrcaError":
        return "the remote worktree operation failed during landing"
    return f"landing could not advance from {state} ({kind})"


def flags(loop, project, pending, tickets):
    down, now = loop._down(), loop.clock()
    times, alerts = landing_slot.snapshot(loop, project, tickets, now - rounds.IDLE_ROUND_SECONDS)
    found = {alert["issue"]: alert for alert in alerts}
    for state in pending:
        if state.state not in LANDING_STATES or not landing_ci_allowed(state) or (state.issue in found and times[state.issue] is not None):
            continue
        at = state.updated_at
        if host_unavailable(loop, project, state, down):
            reason = "the landing worktree host is unavailable"
        elif error := loop.jobs.error(job_key(state)):
            reason = decision_reason(error, state.state)
        elif state.state == "landing" and now - at > rounds.IDLE_ROUND_SECONDS and loop.missing_landing_ci.get(state.key) == state.head_sha:
            reason = f"no CI run on landing head {state.head_sha[:10]} after {int((now - at) // 60)} min"
        elif state.state == "push" and (taken := times.get(state.issue, at)) is not None:
            at = max(at, taken)
            if now - at < rounds.IDLE_ROUND_SECONDS:
                continue
            reason = f"push has not advanced for {int((now - at) // 60)} min"
        else:
            continue
        found[state.issue] = {"repository": state.repository, "issue": state.issue, "tier": state.tier, "condition": "landing", "at": at, "reason": reason}
    return list(found.values())


def advance(loop, project, state):
    landing_tracking.retry_tracking(lambda: advance_landing(loop, project, state), state, NO_BASE)


def gone_coder(orca, dispatch, terminal) -> bool | None:
    try:
        orca.show_terminal(terminal, timeout=10)
    except OrcaError as error:
        return error.code in TERMINAL_GONE and exited(orca, dispatch, terminal, terminal_gone=True)
    return None


def advance_landing(loop, project, state):
    repo, issue = state.key
    with advisor_lock(repo, issue), open_project(project.database) as store:
        if not store.match_unleased_round(state) or store.blocks_landing(state, project):
            return
        row = landing_tracking.fresh_issue(loop.tracking, repo, issue)
        if state.state == "landing" and finish_merged(loop, project, state, store, row):
            return
        ticket, info = read_ticket(row, loop.machine["tiers"])
        if not ticket.open or held_or_nonwork(ticket) or ticket.open_blockers:
            return
        if info.branch != state.branch:
            raise LandingWait("the ticket branch no longer matches the reviewed round")
        if host_unavailable(loop, project, state, loop._down()):
            raise LandingWait("the landing worktree host is unavailable")
        orca = loop.orcas[state.host]
        if not parking.owns_round(store, state) and not stop_confirmed(
                orca, loop.accounts, state.dispatch, state.terminal, host=state.host, handoff=(project.database, state), gone_coder=gone_coder):
            raise LandingWait("waiting for the outgoing worker to stop before landing")
        observed = fresh_head(repo, state.branch)
        if observed is None:
            raise LandingWait("no fresh task branch head for landing")
        if observed != state.head_sha and not (state.state == "landing" and observed == state.reviewed_sha):
            store.hold_round(state, moved(state, observed), replace=state.blocked)
            return
        if not project.landing and not store.serial_turn(state):
            return
        git = LandingGit(orca, state.worktree, state.branch, project.base_branch)
        if git.missing():
            if observed != state.head_sha:
                raise LandingWait("the landing worktree is gone and the task branch is not at the recorded head")
            git.restore(checkout_path(orca, project.hosts[state.host]), state.head_sha)
            loop.log(f"fleet loop: {repo}#{issue} recreated the landing worktree {state.worktree} at {state.head_sha}")
        if project.landing and state.state != "landing_check":
            return batch_prepare.prepare(loop, project, state, store, row, info, git)
        if state.state != "push":
            remove_finder_files(git)
        pulls = LandingPulls(repo, state.branch, project.base_branch)
        if state.state == "push":
            base = state.landing_base if state.reviewed_sha == state.head_sha else None
            if base is None or git.checked("rev-parse", "HEAD") == state.head_sha:
                current_base = base_head(project)
                if current_base != base and not store.enter_landing(state, "push", base=current_base):
                    return
                state = store.ticket_round(repo, issue)
                base = current_base
            head, paths = prepare_push(git, state.head_sha, base)
            if paths:
                notes = "\n".join((f"Merge base {base} into the task branch and resolve:", *paths))
                store.enter_landing(state, "landing_retry", base=base, notes=notes)
            else:
                store.enter_landing(state, "landing", head=head, base=base)
        elif state.state == "landing_check":
            if metadata.check_correction(store, state, git):
                return
            allowed = metadata.configuration(project).get("landing_allow_paths", [])
            carried = git.equivalent(state.reviewed_sha, state.landing_base, state.head_sha, allowed, pathless=store.batch_returned(state))
            store.settle_landing(state, "landing" if carried else "ci_pending")
        else:
            check_landing(loop, project, state, store, git, pulls, observed, row, info)


def base_head(project):
    head = fresh_head(project.repository, project.base_branch)
    if not head:
        raise TrackingError(NO_BASE)
    return head


def check_landing(loop, project, state, store, git, pulls, observed, row, info):
    repo, issue = state.key
    pull = pulls.find()
    landing_tracking.check_group(loop.tracking, repo, row, pull, store)
    if pull and pull["autoMergeRequest"]:
        loop.missing_landing_ci.pop(state.key, None)
    if prepared := metadata.correction(state):
        if (not pull or pull["number"] not in prepared["pulls"] or pull["baseRefName"] != prepared["base"]
                or pull["headRefName"] != state.branch):
            raise LandingWait("The prepared landing PR is unavailable.")
        if observed != state.head_sha and state.head_sha == prepared.get("empty_head"):
            raise LandingWait("The prepared metadata head is no longer on the task branch.")
        changed = False
    else:
        title, body = landing_metadata(loop, project, state, pull, info.plan)
        changed = pull is None or (pull["title"], pull["body"]) != (title, body)
    if pull:
        store.record_owned(issue, "pr", "", str(pull["number"]))
        loop.orcas[state.host].link_pr(state.worktree, pull["number"])
        if pull["headRefOid"] != observed:
            return
        if pull["autoMergeRequest"]:
            if observed == state.head_sha and not state.blocked and conflicting(pull):
                base = base_head(project)
                if pulls.disarm_conflict(pull):
                    notes = f"Merge origin/{project.base_branch} ({base}) and resolve the conflicts in PR #{pull['number']}."
                    store.enter_landing(state, "landing_retry", base=base, notes=notes)
                return
            enabled = timestamp(pull["autoMergeRequest"].get("enabledAt")) or state.updated_at
            age = loop.clock() - enabled
            if age > rounds.IDLE_ROUND_SECONDS:
                status = pull.get("mergeStateStatus") or "UNKNOWN"
                mergeable = pull.get("mergeable") or "UNKNOWN"
                raise LandingWait(f"PR #{pull['number']} auto-merge armed for {int(age // 60)} min "
                                  f"(mergeable: {mergeable}, mergeStateStatus: {status})")
            return
    if (gated := gate_proof.pending(project, git, info.gate, row, state.head_sha)) or state.blocked != approval.WAIT:
        state = update_gate(store, state, gated)
    if pull and (changed or state.blocked or observed != state.head_sha):
        pulls.draft(pull)
        pull = {**pull, "isDraft": True}
    if changed:
        response = pulls.rewrite(pull["number"], title, body) if pull else pulls.create(title, body)
        store.record_owned(issue, "pr", "", str(response["number"]))
        if not pull:
            loop.orcas[state.host].link_pr(state.worktree, response["number"])
    if observed != state.head_sha:
        git.push(observed, state.head_sha)
        store.record_landing_push(state)
    if changed or observed != state.head_sha:
        return
    number = pull["number"]
    workflow, runs, sample = landing_tracking.landing_runs(loop, state)
    if (landing_ci_allowed(state) and conflicting(pull) and (not sample or sample.get("status") == "completed")
            and conflicts.retry_landing(loop, project, state, store, git, pulls, pull, sample)):
        return
    if not metadata.carried_ci(state) and (not sample or sample.get("status") != "completed"):
        pulls.draft(pull)
        if loop.clock() - state.updated_at >= METADATA_TIMEOUT and pulls.requires_check(rounds.METADATA_CHECK, pull):
            _, checks = pulls.required_checks(pull)
            missing_metadata(loop, state, checks)
        return
    conclusion = sample.get("conclusion") if sample and sample.get("status") == "completed" else "success"
    metadata_only = False
    if conclusion in RED or conclusion == "cancelled":
        pulls.draft(pull)
        pull = {**pull, "isDraft": True}
        jobs = loop.tracking.jobs(repo, sample["id"])
        if any(job.get("status") != "completed" for job in jobs):
            return
        metadata_only = metadata.only_metadata_failed(jobs)
        if metadata_only:
            if sample != landing_tracking.latest_landing_run(loop.tracking, state, workflow):
                return
        elif conclusion == "cancelled":
            store.settle_landing(state, "landing", blocked="Landing CI ended with cancelled.")
            return
        elif rounds.stale_run(state, sample):
            return
        else:
            notes, errors = rounds.failed_jobs(loop.tracking, repo, state.head_sha, sample)
            if sample == landing_tracking.latest_landing_run(loop.tracking, state, workflow):
                stale = partial(rounds.stale_check, rounds.admitted_failure(state))
                retry_landing(loop, project, store, state, number, f"Landing CI failed on {state.head_sha}.\n{notes}",
                              {"run": sample, "jobs": jobs, "errors": errors, "required": (pulls, pull, stale)},
                              run=[sample["id"], sample.get("run_attempt")])
            return
    elif conclusion != "success":
        pulls.draft(pull)
        store.settle_landing(state, "landing", blocked=f"Landing CI ended with {conclusion or 'no conclusion'}.")
        return
    if base_head(project) != state.landing_base and not gate_held(loop, state):
        pulls.draft(pull)
        store.settle_landing(state, "push")
        return
    pending, checks = pulls.required_checks(pull)
    current = pulls.find()
    if (not current or (current["number"], current["headRefOid"]) != (number, state.head_sha)
            or info.plan and not metadata.matches_plan(issue, current, info.plan)):
        return
    red = [row for row in checks if row["bucket"] in ("fail", "cancel")]
    if any(row["name"] != rounds.METADATA_CHECK for row in red):
        pulls.draft(current)
        admitted = rounds.admitted_failure(state)
        retry_required_checks(loop, project, store, state, number,
                              [row for row in red if not rounds.stale_check(admitted, row)])
        return
    gate_wait = bool(state.blocked and state.blocked.startswith(GATE_PENDING))
    if metadata_pending(loop, store, state, pulls, current, runs, checks, sample, metadata_only) or pending or (
            state.blocked and state.blocked != approval.WAIT and not gate_wait):
        return
    if sample != landing_tracking.latest_landing_run(loop.tracking, state, workflow) or gate_wait and handed_back_at(state) is not None:
        return
    fresh = landing_tracking.fresh_issue(loop.tracking, repo, issue)
    ticket, info = read_ticket(fresh, loop.machine["tiers"])
    if not ticket.open or held_or_nonwork(ticket) or ticket.open_blockers or info.branch != state.branch:
        return
    landing_tracking.check_group(loop.tracking, repo, fresh, current, store)
    comments = fresh.get("comments") or []
    if gate_wait:
        if gate_proof.pending(project, git, info.gate, fresh, state.head_sha):
            store.settle_landing(state, "landing_retry", notes=gate_round_notes(state, info.gate),
                                 failure=gate_record(info.gate, sample, metadata.correction(state)))
        return
    paths = metadata.configuration(project).get("operator_approval_paths", [])
    if not git.approved(state.landing_base, state.head_sha, paths, approval.approvals(comments)):
        pulls.draft(current)
        if state.blocked != approval.WAIT:
            store.hold_round(state, approval.WAIT)
    elif not update_gate(store, state, gate_proof.pending(project, git, info.gate, fresh, state.head_sha)).blocked and store.serial_landing(repo):
        pulls.enable(current, state.head_sha)
