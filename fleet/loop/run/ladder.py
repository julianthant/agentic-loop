import json
from datetime import datetime, timezone
from functools import partial

from fleet.github.client import GitHub
from fleet.loop.escalation import NEXT_TIER, RED, trusted
from fleet.loop.issue import decision_issue
from fleet.loop.run import rounds
from fleet.loop.run.gates import is_gate_round
from fleet.post_signature import FLEET
from fleet.store import open_project
from fleet.store.ladder import advise_round, clear_ladder, fail_round, ladder_steps, promote_round

ADVISED_ROUNDS = 2
FAILED_LABEL = "failed"
LIMIT_CONDITIONS = frozenset({"ci-round", "fix-round"})


def enabled(machine):
    return machine.get("failure_ladder", True) is not False


def base():
    return max(0, rounds.ROUND_LIMIT - ADVISED_ROUNDS)


def at_limit(state, limit):
    if state.blocked is not None:
        return False
    if state.state == "ci_failed":
        return not is_gate_round(state) and state.ci_rounds >= limit
    return state.state == "fix" and state.fix_rounds >= limit


def next_step(state, step, limit):
    if not at_limit(state, limit):
        return None
    if step is None:
        return "advise"
    if step == "advised" and state.tier == "normal":
        return "promote"
    return "fail"


def kind_of(state):
    return ("red CI", state.ci_rounds) if state.state == "ci_failed" else ("FIX", state.fix_rounds)


def advice(state):
    kind, count = kind_of(state)
    reason = f"{count} {kind} rounds on the {state.tier} tier at {state.head_sha[:12]}"
    after = "moves the ticket to the hard tier" if state.tier == "normal" else "ends the ticket as failed"
    return "\n".join([
        f"Fleet failure ladder: this ticket reached {count} {kind} rounds on the {state.tier} tier.",
        f'Before changing code, run `fleet escalate {state.issue} --reason "{reason}"`, wait for its Diagnosis '
        "and fix from it.",
        f"This tier allows {ADVISED_ROUNDS} more rounds; after them the loop {after}.",
    ])


def promotion(state):
    return (f"Fleet failure ladder: the {state.tier} tier spent its advice budget, so this round runs on the "
            f"{NEXT_TIER[state.tier]} tier. Read the Diagnosis history on the issue before continuing.")


def headline(issue, tier, mark):
    return f"Failed: Fleet ended #{issue} on the {tier} tier at {mark}."


def report(issue, tier, mark, steps, diagnoses, blocked, *, cause=None):
    lines = [headline(issue, tier, mark)]
    if cause:
        lines.append(f"Cause: {cause}")
    lines.append("Rounds per tier:" if steps else "Rounds per tier: none recorded")
    for row in steps.values():
        last = f"; last failure {row['last']}" if row.get("last") else ""
        lines.append(f"- {row['tier']}: {row['ci_rounds']} red CI rounds, {row['fix_rounds']} FIX rounds{last}")
    lines.append("Diagnoses:" if diagnoses else "Diagnoses: none")
    lines.extend(f"- {url}" for url in diagnoses)
    names = ", ".join(f"{repo}#{number}" for repo, number in blocked) or "none"
    lines.append(f"Blocked behind this ticket: {names}")
    lines.append("Blocker links stay in place. To retry, remove the `failed` label and post a trusted `Ruling:` "
                 "with `Resets: CI count` or `Resets: FIX count` on line two.")
    return "\n".join(lines)


def last_failure(store, state):
    if state.state == "fix":
        verdict = store.canonical_verdict(*state.key, state.head_sha)
        return verdict.url if verdict else None
    run = (json.loads(state.failure) if state.failure else {}).get("run")
    return f"https://github.com/{state.repository}/actions/runs/{run[0]}" if run else None


def failure_notes(loop, state):
    workflow = loop.tracking.task_workflow(state.repository)
    run = rounds.latest_run(loop.tracking.commit_runs(state.repository, state.head_sha).values(), state, workflow)
    if run and run.get("status") == "completed" and run.get("conclusion") in RED:
        return rounds.failed_jobs(loop.tracking, state.repository, state.head_sha, run)[0]
    return None


def climb(reset, loop, project, state):
    with open_project(project.database) as store:
        before = store.ticket_round(*state.key)
    reset(loop, project, state)
    with open_project(project.database) as store:
        current = store.ticket_round(*state.key)
        if current != state:
            if before == state and current is not None and current.tier == state.tier:
                clear_ladder(store, state.issue, state.tier)
            return
        if not store.match_unleased_round(state) or not enabled(loop.machine):
            return
        steps, last = ladder_steps(store, state.issue), last_failure(store, state)
    step = next_step(state, (steps.get(state.tier) or {}).get("step"), rounds.ROUND_LIMIT)
    if step == "advise":
        notes = state.notes
        if notes is None and state.state == "ci_failed":
            notes = failure_notes(loop, state)
        text = advice(state)
        with open_project(project.database) as store:
            advise_round(store, state, base=base(), notes=f"{notes}\n\n{text}" if notes else text, last=last)
    elif step == "promote":
        text = promotion(state)
        with open_project(project.database) as store:
            promote_round(store, state, tier=NEXT_TIER[state.tier], base=base(),
                          notes=f"{state.notes}\n\n{text}" if state.notes else text, last=last)
    elif step == "fail":
        with open_project(project.database) as store:
            if not fail_round(store, state, base=base(), last=last):
                return
        end_ticket(loop, project, state.issue, state.tier, state.head_sha)


def blocked_behind(loop, repo, issue):
    return [(repo, row["number"]) for row in loop.tracking.issues(repo) if row.get("state") == "open"
            and any(link.get("number") == issue
                    and ((link.get("repository") or {}).get("nameWithOwner") or repo).casefold() == repo.casefold()
                    for link in row.get("blocked_by") or ())]


def end_ticket(loop, project, issue, tier, mark, cause=None):
    repo = project.repository
    comments = trusted(decision_issue(loop.tracking, repo, issue).get("comments") or [])
    first = headline(issue, tier, mark)
    if not any(row["body"].splitlines()[0] == first for row in comments):
        diagnoses = [row.get("html_url") or row["body"].splitlines()[0] for row in comments
                     if row["body"].startswith("Diagnosis: round ")]
        with open_project(project.database) as store:
            steps = ladder_steps(store, issue)
        GitHub().comment(repo, issue, report(issue, tier, mark, steps, diagnoses,
                                             blocked_behind(loop, repo, issue), cause=cause), by=FLEET)
    loop.tracking.write_labels(repo, issue, {FAILED_LABEL}, set())


def screen(loop, project, states, flags):
    if not enabled(loop.machine):
        return flags
    kept = []
    for flag in flags:
        state = states.get(flag["issue"])
        if flag["condition"] in LIMIT_CONDITIONS and state and at_limit(state, rounds.ROUND_LIMIT):
            continue
        if flag["condition"] == "after-advice":
            if not loop.paused:
                mark = state.head_sha if state and state.head_sha else datetime.fromtimestamp(
                    flag["at"], timezone.utc).isoformat(timespec="seconds")
                loop.jobs.submit((project.repository, "failure ladder", flag["issue"]), partial(
                    end_ticket, loop, project, flag["issue"], flag["tier"], mark, flag["reason"]), log=loop.log)
            continue
        kept.append(flag)
    return kept
