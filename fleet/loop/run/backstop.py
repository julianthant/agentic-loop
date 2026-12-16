import json
import re
from functools import partial
from hashlib import sha256
from math import floor
from time import time

from fleet.loop.run.custody import stop_confirmed
from fleet.github.client import GitHub
from fleet.github.tickets import link_blockers
from fleet.loop.decide import PROMPT_AGE, held_or_nonwork
from fleet.loop.escalation import AFTER_ADVICE, evidence, timestamp, trusted
from fleet.loop.issue import decision_issue
from fleet.loop.run import tells
from fleet.loop.run._dependency_wait import PERSON_STEP, blockers, dependency_refs, wait_step
from fleet.loop.run.advisor import advisor_lock
from fleet.loop.run.dependency_resume import RESUME_HOLD
from fleet.loop.run.inputs import TrackingError, read_ticket
from fleet.orca import OrcaError
from fleet.store import Decision, DecisionsStore, StoreError, open_project

STUCK_SECONDS = 3 * 3600
SETTLED_WAIT_SECONDS = 7 * 24 * 3600
FIX_LIMIT = 3
QUESTION_ID = re.compile(r"\bmsg_\w+")
PROGRESS_PROMPT = "Fleet has not seen ticket progress. Record your next step or report the blocker with fleet ask."


def settle_key(repository, row):
    return f"{repository}#{row['issue']}:{row['tier']}:{row['condition']}:{row['at']}"


def decision_id(repository, row):
    key = settle_key(repository, row)
    return f"{key}:{sha256(row['reason'].encode()).hexdigest()[:16]}" if row["condition"] in (RESUME_HOLD, "cleanup") else key


def round_waits(rows, states, leases):
    coders = {lease.issue: lease for lease in leases if lease.role == "coder"}
    waits = {}
    for row in rows:
        issue = row["number"]
        state, lease = states.get(issue), coders.get(issue)
        blocked = _reason(state.blocked if state else None)
        step = _reason(((row.get("card") or {}).get("step") or {}).get("text"))
        recorded = tells.recorded_wait(blocked) or tells.recorded_wait(step)
        waits[issue] = json.dumps([state.updated_at if state else None, lease.session.dispatch if lease else None,
                                   blocked, step]) if recorded else None
    return waits


def publish_backstop(accounts, repository, flags, now=None, waits=None, *, unprobed=()):
    DecisionsStore(accounts.path).sync_backstop(repository, [
        Decision(
            decision_id(repository, row),
            "stuck", repository, f"#{row['issue']} {row['reason']}",
            f"https://github.com/{repository}/issues/{row['issue']}", row["at"],
        )
        for row in flags
    ], items={decision_id(repository, row): (settle_key(repository, row), row["issue"]) for row in flags},
        waits=waits or {}, now=time() if now is None else now, hold=SETTLED_WAIT_SECONDS,
        retain={settle_key(repository, row) for row in unprobed})


def check_backstop(project, tracking, jobs, tickets, infos, leases, now, log, orcas, progress_window, admit,
                   snapshots, fresh_blocker, accounts):
    active = [row for row in leases if row.role == "coder" and (ticket := tickets.get(row.issue)) and ticket.open
              and not held_or_nonwork(ticket)]
    if active:
        jobs.submit((project.repository, "backstop"),
                    lambda: refresh(project, tracking, infos, active, now, log, orcas, progress_window,
                                    partial(_prompt_later, jobs, admit, tracking),
                                    partial(_wake_later, jobs, admit, tracking, fresh_blocker), snapshots))
    with open_project(project.database) as store:
        if orcas:
            _publish_waits(project, tracking, jobs, tickets, leases, orcas, store.ticket_rounds(project.repository),
                           snapshots, fresh_blocker, accounts)
        return [
            {"repository": project.repository, "issue": row.issue, "tier": row.session.tier,
             "condition": condition, **flag}
            for row in active
            for state in [store.backstop(row.issue, row.session.tier)]
            if state
            for condition, flag in state["flags"].items()
            if flag and (condition == "fix" or state.get("escalations") == row.escalations)
        ]


def _publish_waits(project, tracking, jobs, tickets, leases, orcas, states, snapshots, fresh_blocker, accounts):
    leased = {lease.issue for lease in leases}
    for issue, state in states.items():
        ticket = tickets.get(issue)
        if issue in leased or not ticket or not ticket.open or held_or_nonwork(ticket):
            continue
        refs = blockers(state)
        if refs and (state.repository.casefold(), issue) not in refs and any(snapshots.get(ref) != "closed" for ref in refs):
            jobs.submit((state.repository, "declared wait", issue), partial(
                _publish_wait, project, tracking, orcas.get(state.host), state, refs, fresh_blocker, accounts))


def _publish_wait(project, tracking, orca, state, refs, fresh_blocker, accounts):
    repo, issue = state.key
    with advisor_lock(repo, issue):
        with open_project(project.database) as store:
            if not store.match_unleased_round(state):
                return
        row = decision_issue(tracking, repo, issue)
        ticket, _ = read_ticket(row)
        if not ticket.open or held_or_nonwork(ticket):
            return
        linked = {((link.get("repository") or {}).get("nameWithOwner", repo).casefold(), link["number"]): link["state"]
                  for link in row.get("blocked_by") or ()}
        pending = {ref for ref in refs if linked.get(ref) == "OPEN"}
        for ref in sorted(refs - linked.keys()):
            try:
                if fresh_blocker(ref) == "open":
                    pending.add(ref)
            except TrackingError:
                continue
        if not pending:
            return
        if (missing := sorted(pending - linked.keys())) and not link_blockers(GitHub(), repo, issue, missing):
            return
        step = wait_step(repo, pending)
        if ((row.get("card") or {}).get("step") or {}).get("text") != step:
            tracking.write_card(repo, issue, "step", step)
        if ticket.agent_state != "Waiting":
            tracking.write_card(repo, issue, "stage", "Waiting")
        if orca is not None and orca.terminal_alive(state.terminal):
            stop_confirmed(orca, accounts, state.dispatch, state.terminal, host=state.host,
                           handoff=(project.database, state))


def _prompt_later(jobs, admit, tracking, project, lease, orca, generation, now, log):
    jobs.submit((project.repository, "progress prompt", lease.issue),
                partial(_prompt, admit, tracking, project, lease, orca, generation, now, log))


def _prompt(admit, tracking, project, lease, orca, generation, now, log):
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
        admit(project, lease, lambda current: tells.unless_parked(tracking, project, current, send))
    except (OrcaError, StoreError, TrackingError) as error:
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


def _wait_state(previous, issue, round_state, lease, now):
    if not (reason := tells.parked_reason(issue, round_state)):
        return None
    saved = previous.get("wait")
    owner = list(lease.session.worker_identity)
    blocked = round_state and round_state.blocked and reason == _reason(round_state.blocked)
    if PERSON_STEP.match(reason):
        step = (lease.harness or {}).get("step") or {}
        since = round_state.updated_at if blocked else step.get("at", lease.tier_started_at or lease.started_at)
        wait = {"reason": reason, "owner": owner, "park": lease.park_id, "since": since}
        asked = None if blocked else step.get("questions")
        return wait | {"questions": asked} if asked else wait
    if saved and (saved["reason"], saved["owner"]) == (reason, owner):
        return saved
    turn = (lease.harness or {}).get("turn") or {}
    since = round_state.updated_at if blocked else turn["at"] if turn.get("phase") == "idle" else now
    return {"reason": reason, "owner": owner, "since": since, "observed_at": now, "notified": False}


def _reason(text):
    return (text or "").replace("`", " ").strip()


def _seen_answers(store, lease):
    return store.ruling_ids(lease), store.prompted_questions(lease)


def _answered_questions(body, at, questions):
    asked = [question for question, asked_at in questions if floor(asked_at) <= at]
    if named := QUESTION_ID.findall(body):
        return [question for question in asked if question in named]
    return asked if len(asked) == 1 else []


def _early_answer(wait, body, at, prompted):
    if body.splitlines()[1:2] and body.splitlines()[1].startswith("Resets:"):
        return False
    return any(floor(prompted.get(question, 0)) <= at
               for question in _answered_questions(body, at, wait.get("questions", [])))


def _pending_rulings(wait, comments, seen):
    start = floor(wait["since"])
    recorded, prompted = seen
    return sorted((at, row["id"], row["body"]) for row in comments
                  if row["body"].startswith("Ruling:") and row.get("id") is not None and row["id"] not in recorded
                  and ((at := timestamp(row.get("created_at"))) >= start or _early_answer(wait, row["body"], at, prompted)))


def _wake_candidate(wait, repo, snapshots, comments, lease, seen):
    reason = wait["reason"]
    if PERSON_STEP.match(reason):
        if lease.wake and lease.wake["state"] != "sent":
            return False
        return bool(_pending_rulings(wait, comments, seen))
    refs = dependency_refs(reason, repo, lease.issue)
    return not wait["notified"] and refs and all(snapshots.get(ref) != "open" for ref in refs)


def _wake_later(jobs, admit, tracking, fresh_blocker, project, lease, orca, wait):
    jobs.submit((project.repository, "wait wake", lease.issue),
                partial(admit, project, lease, partial(_wake, tracking, fresh_blocker, project, orca, wait)))


def _wake(tracking, fresh_blocker, project, orca, wait, lease):
    repo, issue, tier = project.repository, lease.issue, lease.session.tier
    refs = dependency_refs(wait["reason"], repo, issue)
    if any(fresh_blocker(ref) != "closed" for ref in sorted(refs)):
        return
    row = decision_issue(tracking, repo, issue)
    ticket, _ = read_ticket(row)
    with open_project(project.database) as store, store.question_admission():
        state = store.backstop(issue, tier)
        if (state.get("wait") != wait or not ticket.open or held_or_nonwork(ticket)
                or tells.parked_reason(row, store.ticket_round(repo, issue)) != wait["reason"]):
            return
        if PERSON_STEP.match(wait["reason"]):
            current = next((row for row in store.list_leases()
                            if row.issue == issue and row.role == lease.role and row.session == lease.session), None)
            if not current or current.park_id != wait["park"]:
                return
            step = (current.harness or {}).get("step")
            if step and _reason(step["text"]) != wait["reason"]:
                return
            asked = store.coder_questions(issue, lease.session.dispatch, lease.session.terminal)
            for at, ruling, body in _pending_rulings(wait, trusted(row.get("comments") or []),
                                                     _seen_answers(store, current)):
                store.queue_ruling(current, ruling, _answered_questions(body, at, asked))
            return
    if not refs or ticket.open_blockers:
        return
    host, terminal, dispatch = lease.session.worker_identity
    reason_key = sha256(wait["reason"].encode()).hexdigest()[:16]
    orca.send_mail(to=terminal, kind="handoff", subject=f"#{issue} wait resolved",
                   body=f"{wait['reason']}\nRead the current issue, update the card Step, and continue the round.",
                   request=f"fleet:wait:{repo}:{issue}:{host}:{terminal}:{dispatch}:{wait['observed_at']}:{reason_key}")
    with open_project(project.database) as store, store.question_admission():
        state = store.backstop(issue, tier)
        if state.get("wait") == wait:
            store.save_backstop(lease, state | {"wait": wait | {"notified": True}})


def _reset(previous, lease, head, ruling, now):
    since = lease.tier_started_at or lease.started_at
    changed = bool(previous) and head is not None and head != previous.get("head")
    head_at = now if changed else previous.get("head_at", since)
    return max(ruling, lease.escalated_at or 0, head_at, since), head_at


def _needs_comments(previous, lease, head, runs, branch, workflow, now, seen, comments):
    comments = trusted(comments)
    wait = previous.get("wait")
    if wait and PERSON_STEP.match(wait["reason"]) and _pending_rulings(wait, comments, seen):
        return True
    tier = lease.session.tier
    (ruling, fix_ruling), fixes, failed = evidence(
        comments, runs, tier=tier, since=lease.tier_started_at or lease.started_at,
        branch=branch, head=head, workflow=workflow,
    )
    flags = previous.get("flags", {})
    reset, _ = _reset(previous, lease, head, ruling, now)
    return (ruling > previous.get("reset", 0) or fix_ruling != previous.get("fix_ruling", 0)
            or len(fixes) >= FIX_LIMIT and not flags.get("fix")
            or tier == "hard" and len(failed) >= AFTER_ADVICE
            and (not flags.get("after-advice") or reset > previous.get("reset", 0)))


def refresh(project, tracking, infos, leases, now, log, orcas, progress_window, prompt, wake, snapshots):
    repo = project.repository
    heads, runs, workflow = tracking.heads(repo), tracking.runs(repo), tracking.task_workflow(repo)
    for lease in leases:
        branch = infos[lease.issue].branch
        try:
            with open_project(project.database) as store:
                saved = store.backstop(lease.issue, lease.session.tier)
                seen = _seen_answers(store, lease)
            screen = partial(_needs_comments, saved, lease, heads.get(branch), runs.values(), branch, workflow, now, seen)
            issue = decision_issue(tracking, repo, lease.issue, screen=screen)
            comments = trusted(issue["comments"]) if issue.get("comments") is not None else None
            card_stage = ((issue.get("card") or {}).get("stage") or {}).get("name") or lease.stage
            noted_at = progress_note_at(project, lease, now)
            with open_project(project.database) as store, store.question_admission():
                previous = store.backstop(lease.issue, lease.session.tier)
                wait = _wait_state(previous, issue, store.ticket_round(repo, lease.issue), lease, now)
                if not wait and previous.get("wait"):
                    noted_at = now
                state = decide_backstop(previous, lease, heads.get(branch), comments, runs.values(), branch, workflow,
                                        now, card_stage, noted_at, progress_window)
                if wait:
                    state.update(wait=wait, progress_prompt_due=False)
                    state["flags"].pop("no-commit", None)
                if state != previous:
                    store.save_backstop(lease, state)
            if not (orca := orcas.get(lease.session.host)):
                continue
            if wait and _wake_candidate(wait, repo, snapshots, comments or [], lease, seen):
                wake(project, lease, orca, wait)
            elif state.get("progress_prompt_due"):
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
    if comments is None:
        ruling, fix_ruling = previous.get("reset", 0), previous.get("fix_ruling", 0)
        fixes, failed = {}, {}
    else:
        (ruling, fix_ruling), fixes, failed = evidence(
            comments, runs, tier=tier, since=since, branch=branch, head=head, workflow=workflow,
        )
    prior_head = previous.get("head")
    reset, head_at = _reset(previous, lease, head, ruling, now)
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
