from dataclasses import replace
from functools import partial

from fleet.github.batch import contains_member
from fleet.github.checkout import ensure_commit
from fleet.loop.decide.landing_mode import closed_work, may_prepare, mode_problem, paused_work, pinned_checks
from fleet.loop.run import batch_landing, landing, landing_tracking, metadata, rounds
from fleet.loop.run.advisor import advisor_lock
from fleet.loop.run.metadata import configured
from fleet.loop.run.settlement import fresh_head
from fleet.orca.adapter import retry_id
from fleet.orca.custody import host_lock
from fleet.store import StoreError, open_project
from fleet.store.landing_mode import SERIAL

STEPS = 12


def landing_lock(project, *, blocking=True):
    return host_lock(f"landing-{retry_id(str(project.database.resolve()))}", blocking=blocking)


def job_key(project):
    return project.repository, "landing batch"


def read(loop, project):
    try:
        with open_project(project.database) as store:
            holders = {(repo, issue) for repo, issue, held in store.landing_slot() if held}
            return store.landing_mode(project.repository), store.landing_batch(), holders, store.landing_snapshot("")[0]
    except StoreError as error:
        loop.log(f"fleet loop: {project.repository}: {error}")
        return dict(SERIAL), None, set(), {}


def submit(loop, project):
    mode = read(loop, project)[0]
    if mode["mode"] == "batch":
        loop.jobs.submit(job_key(project), partial(step, loop, project))
    return mode


def paused(loop, project, pending, tickets, states):
    mode, _, holders, _ = read(loop, project)
    if mode["phase"] != "steady":
        rounds.watch_pending(loop, project, paused_work(mode, pending, holders))
    for state in pinned_checks(mode, states, tickets):
        key = (project.repository, "verdict", state.issue, "reviewer", state.head_sha)
        loop.jobs.submit(key, partial(check_pinned, loop, project, state, tickets), log=loop.log)
    for state in closed_work(mode, states, tickets, holders):
        loop.jobs.submit((project.repository, "landing closed", state.issue), partial(settle_closed, loop, project, mode, state))


def check_pinned(loop, project, state, tickets):
    with landing_lock(project):
        with open_project(project.database) as store:
            mode = store.landing_mode(project.repository)
            if not store.match_unleased_round(state) or state not in pinned_checks(mode, {state.issue: state}, tickets):
                return
        watch = state.state == "ci_pending" and state.host in loop.orcas and state.host not in loop._down()
        rounds.reconcile_round(loop, project, state, watch)


def settle_closed(loop, project, mode, state):
    repo, issue = state.key
    with advisor_lock(repo, issue), open_project(project.database) as store:
        if store.landing_mode(repo) != mode or not store.match_unleased_round(state):
            return
        row = landing_tracking.fresh_issue(loop.tracking, repo, issue)
        if row["state"] == "closed":
            landing.finish_merged(loop, project, state, store, row)


def advance(loop, project, state, mode):
    batch = mode["mode"] == "batch"
    if batch and not may_prepare(mode, state, loop.paused):
        return
    if not batch and loop.paused and state.state == "push" and (
            mode["phase"] != "draining" or state.key not in read(loop, project)[2]):
        return
    landing.advance(loop, replace(project, landing=mode if batch else None, landing_revision=mode["revision"]), state)


def step(loop, project):
    try:
        with landing_lock(project, blocking=False):
            for _ in range(STEPS):
                if not progress(loop, project):
                    return
    except BlockingIOError:
        return


def progress(loop, project):
    with open_project(project.database) as store:
        mode, before = store.landing_mode(project.repository), store.landing_batch()
        if mode["mode"] != "batch" or not before and not may_cut(loop, project, store, mode):
            return False
        batch_landing.advance(loop, replace(project, landing=mode))
        after = store.landing_batch()
    return bool(after) and (not before or any(after[key] != before[key] for key in ("generation", "stage")))


def may_cut(loop, project, store, mode):
    if mode["phase"] == "draining":
        return False
    if mode["phase"] == "steady":
        return not loop.paused and metadata.may_cut(replace(project, landing=mode))
    if not mode["cutover"]["generation"]:
        return metadata.may_cut(replace(project, landing=mode))
    base, head = fresh_head(project.repository, project.base_branch), mode["cutover"]["head"]
    if (ensure_commit(project.root, base) and contains_member(project.root, head, base)
            and configured(project) == mode["settings"]):
        store.change_landing_mode(mode, project.repository, phase="steady", cutover=None)
    return False


def flags(loop, project, pending, tickets):
    mode, batch, _, held = read(loop, project)
    if mode["mode"] == "serial":
        return landing.flags(loop, project, pending, tickets)
    found, down, now = {}, loop._down(), loop.clock()

    def flag(issue, at, reason):
        tier = tickets[issue].tier if issue in tickets else "normal"
        found[issue] = {"repository": project.repository, "issue": issue, "tier": tier or "normal",
                        "condition": "landing", "at": at, "reason": reason}

    waiting = [state for state in pending if state.state in landing.LANDING_STATES]
    for state in waiting:
        if landing.host_unavailable(loop, project, state, down):
            flag(state.issue, state.updated_at, "the landing worktree host is unavailable")
        elif error := loop.jobs.error(landing.job_key(state)):
            flag(state.issue, state.updated_at, landing.decision_reason(error, state.state))
    named = mode["cutover"]["heads"][0][0] if mode["cutover"] else waiting[0].issue if waiting else None
    if named is not None and (problem := mode_problem(mode, configured(project), batch)):
        flag(named, mode["at"], problem)
    if batch:
        at = held.get(-batch["generation"]) or mode["at"]
        reasons = list(batch["blockers"])
        if error := loop.jobs.error(job_key(project)):
            reasons.append(landing.decision_reason(error, batch["stage"]))
        if reasons and now - at > rounds.IDLE_ROUND_SECONDS:
            member = next((row["issue"] for row in batch["members"] if row["issue"] is not None),
                          batch["members"][0].get("pull"))
            flag(member, at, f"landing batch {batch['generation']} waits at {batch['stage']}: " + "; ".join(reasons))
    return list(found.values())
