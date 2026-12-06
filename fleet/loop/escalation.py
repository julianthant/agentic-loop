"""Interpret trusted issue history and task CI for both coder controls and the backstop."""

import re
from datetime import datetime
from pathlib import Path

TRUSTED = {"OWNER", "MEMBER", "COLLABORATOR"}
NEXT_TIER = {"normal": "hard", "hard": "top"}
ESCALATION = re.compile(r"Escalation ([1-9][0-9]{0,18}): ")
FIX = re.compile(r"REVIEW VERDICT: FIX ([0-9a-f]{40})")
RED = {"failure", "timed_out", "startup_failure"}
AFTER_ADVICE = 2


def timestamp(value):
    try:
        return datetime.fromisoformat(value).timestamp()
    except (TypeError, ValueError, OverflowError):
        return 0


def trusted(comments):
    return [row for row in comments if row.get("author_association") in TRUSTED and (row.get("body") or "").strip()]


def escalations(comments):
    return {int(match[1]): row for row in comments if (match := ESCALATION.match(row["body"]))}


def evidence(comments, runs, *, tier, since, branch, head, workflow):
    """Return the latest rulings (any, FIX), distinct FIX heads and post-advice failures."""
    asked = escalations(comments)
    ruling = fix_ruling = 0
    diagnosis = None
    fixes = {}
    failed = {}
    for row in comments:
        lines = row["body"].splitlines()
        at = timestamp(row.get("created_at"))
        if at < int(since):
            continue
        if lines[0].startswith("Ruling:"):
            ruling = at
            diagnosis = None
            failed.clear()
            if lines[1:2] == ["Resets: FIX count"]:
                fix_ruling = at
                fixes.clear()
        elif (match := FIX.fullmatch(lines[0].strip())) and lines[1:2] == [f"Tier: {tier}"]:
            fixes[match[1]] = at
            if diagnosis is not None:
                failed[match[1]] = at
        elif diagnosis is None and (match := re.fullmatch(r"Diagnosis: round (\d{1,19})", lines[0])):
            ask = asked.get(int(match[1]))
            if (ask and "Transition: hard" not in ask["body"].splitlines()[2:]
                    and lines[1:2] == [f"Tier: {NEXT_TIER.get(tier)}"]):
                diagnosis = at

    if diagnosis is not None and head:
        latest = max(
            (run for run in runs if run.get("head_sha") == head and run.get("head_branch") == branch
             and Path(run.get("path") or "").name == workflow),
            key=lambda run: (run.get("run_number") or 0, run.get("run_attempt") or 0, timestamp(run.get("created_at"))),
            default=None,
        )
        if latest and latest.get("status") == "completed" and latest.get("conclusion") in RED:
            at = timestamp(latest.get("run_started_at") or latest.get("created_at"))
            if at >= diagnosis:
                failed[head] = max(failed.get(head, 0), timestamp(latest.get("updated_at")) or at)
    return (ruling, fix_ruling), fixes, failed
