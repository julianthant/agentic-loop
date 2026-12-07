from functools import partial

from fleet.loop.decide import PROMPT_AGE, held_or_nonwork
from fleet.loop.escalation import AFTER_ADVICE, evidence, trusted
from fleet.loop.run.inputs import TrackingError
from fleet.orca import OrcaError
from fleet.store import Decision, DecisionsStore, StoreError, open_project

STUCK_SECONDS = 3 * 3600
FIX_LIMIT = 3
PROGRESS_PROMPT = "Fleet has not seen ticket progress. Record your next step or report the blocker with fleet ask."


def publish_backstop(accounts, repository, flags):
    DecisionsStore(accounts.path).sync_backstop(repository, (
        Decision(
            f"{repository}#{row['issue']}:{row['tier']}:{row['condition']}:{row['at']}",
            "stuck", repository, f"#{row['issue']} {row['reason']}",
            f"https://github.com/{repository}/issues/{row['issue']}", row["at"],
        )
        for row in flags
    ))


def check_backstop(project, tracking, jobs, tickets, infos, leases, now, log, orcas, progress_window, admit):
    active = [row for row in leases if row.role == "coder" and (ticket := tickets.get(row.issue)) and ticket.open
              and not held_or_nonwork(ticket)]
    if not active:
        return []
    jobs.submit((project.repository, "backstop"),
                lambda: refresh(project, tracking, infos, active, now, log, orcas, progress_window,
                                        partial(_prompt_later, jobs, admit)))
    with open_project(project.database) as store:
        return [
            {"repository": project.repository, "issue": row.issue, "tier": row.session.tier,
             "condition": condition, **flag}
            for row in active
            for state in [store.backstop(row.issue, row.session.tier)]
            if state
            for condition, flag in state["flags"].items()
            if flag and (condition == "fix" or state.get("escalations") == row.escalations)
        ]


def _prompt_later(jobs, admit, project, lease, orca, generation, now, log):
    jobs.submit((project.repository, "progress prompt", lease.issue),
                partial(_prompt, admit, project, lease, orca, generation, now, log))


def _prompt(admit, project, lease, orca, generation, now, log):
    def send(current):
        if not _mark_prompted(project, lease, generation, now, now):
            return False
        try:
            orca.send_text(current.session.terminal, PROGRESS_PROMPT)
        except OrcaError:
            _mark_prompted(project, lease, generation, now, None)
            raise
        return True

    try:
        admit(project, lease, send)
    except (OrcaError, StoreError) as error:
        log(f"fleet loop: {project.repository}#{lease.issue}: {error}")


def _generation(state):
    return state.get("head"), state.get("progress_at")


def _mark_prompted(project, lease, generation, expected, prompted_at):
    with open_project(project.database) as store, store.question_admission():
        current = next((row for row in store.list_leases() if row.issue == lease.issue and row.role == lease.role), None)
        if current is None or current.session != lease.session or current.escalations != lease.escalations:
            return False
        state = store.backstop(lease.issue, lease.session.tier)
        due = state.get("progress_prompt_due") if prompted_at else state.get("progress_prompted_at") == expected
        if not due or _generation(state) != generation:
            return False
        store.save_backstop(lease, {**state, "progress_prompted_at": prompted_at,
                                    "progress_prompt_due": prompted_at is None})
    return True


def refresh(project, tracking, infos, leases, now, log, orcas, progress_window, prompt):
    repo = project.repository
    heads, runs, workflow = tracking.heads(repo), tracking.runs(repo), tracking.task_workflow(repo)
    for lease in leases:
        branch = infos[lease.issue].branch
        try:
            issue = tracking.issue(repo, lease.issue)
            comments = trusted(issue.get("comments") or [])
            card_stage = ((issue.get("card") or {}).get("stage") or {}).get("name") or lease.stage
            noted_at = progress_note_at(project, lease, now)
            with open_project(project.database) as store, store.question_admission():
                previous = store.backstop(lease.issue, lease.session.tier)
                state = decide_backstop(previous, lease, heads.get(branch), comments, runs.values(), branch, workflow,
                                        now, card_stage, noted_at, progress_window)
                if state != previous:
                    store.save_backstop(lease, state)
            if state.get("progress_prompt_due") and (orca := orcas.get(lease.session.host)):
                prompt(project, lease, orca, _generation(state), now, log)
        except (OrcaError, TrackingError, StoreError) as error:
            log(f"fleet loop: {repo}#{lease.issue}: {error}")


def progress_note_at(project, lease, now):
    note = project.root / "roadmap" / "tickets" / str(lease.issue) / "progress.md"
    try:
        written_at = note.stat().st_mtime
    except OSError:
        written_at = 0
    return min(now, max((lease.harness or {}).get("progress_at") or 0, written_at))


def decide_backstop(previous, lease, head, comments, runs, branch, workflow, now, card_stage, noted_at, progress_window):
    since = lease.tier_started_at or lease.started_at
    tier = lease.session.tier
    (ruling, fix_ruling), fixes, failed = evidence(
        comments, runs, tier=tier, since=since, branch=branch, head=head, workflow=workflow,
    )
    prior_head = previous.get("head")
    head_changed = bool(previous) and head is not None and head != prior_head
    head_at = now if head_changed else previous.get("head_at", since)
    escalation = lease.escalated_at or 0
    reset = max(ruling, escalation, head_at, since)
    flags = {condition: flag for condition, flag in previous.get("flags", {}).items() if flag}
    if reset > previous.get("reset", 0):
        flags.pop("after-advice", None)
    if fix_ruling != previous.get("fix_ruling", 0):
        flags.pop("fix", None)
    state = {"head": head or prior_head, "head_at": head_at, "reset": reset, "fix_ruling": fix_ruling, "flags": flags,
             "escalations": lease.escalations}
    stage_at = now if previous.get("card_stage", card_stage) != card_stage else 0
    progress_at = max(previous.get("progress_at", 0), reset, noted_at, stage_at)
    prompted_at = previous.get("progress_prompted_at")
    if progress_at > previous.get("progress_at", 0):
        flags.pop("no-commit", None)
        prompted_at = None
    due = now - progress_at >= progress_window
    if due and prompted_at is not None and now - prompted_at >= PROMPT_AGE:
        flags.setdefault("no-commit", {"reason": "stuck: no commit, progress note or card stage change", "at": now})
    state.update(card_stage=card_stage, progress_at=progress_at, progress_prompted_at=prompted_at,
                 progress_prompt_due=due and prompted_at is None)
    if len(fixes) >= FIX_LIMIT:
        flags.setdefault("fix", {"reason": f"stuck: {len(fixes)} FIX rounds", "at": now})
    if (tier == "hard" and len(failed) >= AFTER_ADVICE
            and (head in failed or max(failed.values()) >= int(reset))):
        flags.setdefault("after-advice", {"reason": f"stuck after advice: {len(failed)} rounds", "at": now})
    return state
