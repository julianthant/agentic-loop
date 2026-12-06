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


def evidence(comments, runs, *, tier, since, branch, workflow):
    """One failed round per head, from a FIX or the latest still-red run of the task workflow."""
    asked = escalations(comments)
    ruling = 0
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
            fixes.clear()
            failed.clear()
        elif (match := FIX.fullmatch(lines[0].strip())) and lines[1:2] == [f"Tier: {tier}"]:
            fixes[match[1]] = at
            if diagnosis is not None:
                failed[match[1]] = at
        elif diagnosis is None and (match := re.fullmatch(r"Diagnosis: round (\d{1,19})", lines[0])):
            ask = asked.get(int(match[1]))
            if (ask and "Transition: hard" not in ask["body"].splitlines()[2:]
                    and lines[1:2] == [f"Tier: {NEXT_TIER.get(tier)}"]):
                diagnosis = at

    if diagnosis is not None:
        latest = {}
        for run in runs:
            head = run.get("head_sha")
            if (not head or run.get("head_branch") != branch
                    or Path(run.get("path") or "").name != workflow):
                continue
            order = (run.get("run_number") or 0, run.get("run_attempt") or 0, timestamp(run.get("created_at")))
            if head not in latest or order > latest[head][0]:
                latest[head] = order, run
        for head, (_, run) in latest.items():
            at = timestamp(run.get("run_started_at") or run.get("created_at"))
            if at >= diagnosis and run.get("status") == "completed" and run.get("conclusion") in RED:
                failed[head] = max(failed.get(head, 0), timestamp(run.get("updated_at")) or at)
    return ruling, fixes, failed
