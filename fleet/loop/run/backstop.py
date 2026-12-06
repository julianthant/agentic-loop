from fleet.loop.decide import held_or_nonwork
from fleet.loop.escalation import AFTER_ADVICE, evidence, trusted
from fleet.loop.run.inputs import TrackingError
from fleet.store import Decision, DecisionsStore, StoreError, open_project

STUCK_SECONDS = 3 * 3600
FIX_LIMIT = 3


def publish_backstop(accounts, repository, flags):
    DecisionsStore(accounts.path).sync_backstop(repository, (
        Decision(
            f"{repository}#{row['issue']}:{row['tier']}:{row['condition']}"
            + (f":{row['at']}" if row["condition"] == "fix" else ""),
            "stuck", repository, f"#{row['issue']} {row['reason']}",
            f"https://github.com/{repository}/issues/{row['issue']}", row["at"],
        )
        for row in flags
    ))


def check_backstop(project, tracking, jobs, tickets, infos, leases, now, log):
    active = [row for row in leases if row.role == "coder" and (ticket := tickets.get(row.issue)) and ticket.open
              and not held_or_nonwork(ticket)]
    if not active:
        return []
    jobs.submit((project.repository, "backstop"),
                lambda: refresh(project, tracking, infos, active, now, log))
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


def refresh(project, tracking, infos, leases, now, log):
    repo = project.repository
    heads, runs, workflow = tracking.heads(repo), tracking.runs(repo), tracking.task_workflow(repo)
    for lease in leases:
        branch = infos[lease.issue].branch
        try:
            issue = tracking.issue(repo, lease.issue)
            comments = trusted(issue.get("comments") or [])
            with open_project(project.database) as store:
                previous = store.backstop(lease.issue, lease.session.tier)
                state = decide_backstop(previous, lease, heads.get(branch), comments, runs.values(), branch, workflow, now)
                if state != previous:
                    store.save_backstop(lease, state)
        except (TrackingError, StoreError) as error:
            log(f"fleet loop: {repo}#{lease.issue}: {error}")


def decide_backstop(previous, lease, head, comments, runs, branch, workflow, now):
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
        flags.pop("no-commit", None)
        flags.pop("after-advice", None)
    if fix_ruling != previous.get("fix_ruling", 0):
        flags.pop("fix", None)
    state = {"head": head or prior_head, "head_at": head_at, "reset": reset, "fix_ruling": fix_ruling, "flags": flags,
             "escalations": lease.escalations}
    if now - reset >= STUCK_SECONDS:
        flags.setdefault("no-commit", {"reason": f"stuck: no commit for {int((now - reset) // 3600)}h", "at": now})
    if len(fixes) >= FIX_LIMIT:
        flags.setdefault("fix", {"reason": f"stuck: {len(fixes)} FIX rounds", "at": now})
    if (tier == "hard" and len(failed) >= AFTER_ADVICE
            and (head in failed or max(failed.values()) >= int(reset))):
        flags.setdefault("after-advice", {"reason": f"stuck after advice: {len(failed)} rounds", "at": now})
    return state
