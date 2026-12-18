import re
from datetime import datetime
from pathlib import Path

from fleet.post_signature import unsigned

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


def transitioned(row):
    return unsigned(row["body"]).splitlines()[-1:] == ["Transition: hard"]


def has_ci_reset(comments, since):
    for row in trusted(comments):
        lines = row["body"].splitlines()
        if (lines[0].startswith("Ruling:") and lines[1:2] == ["Resets: CI count"]
                and timestamp(row.get("created_at")) > since):
            return True
    return False


def has_fix_reset(comments, since):
    for row in trusted(comments):
        lines = row["body"].splitlines()
        if (lines[0].startswith("Ruling:") and lines[1:2] == ["Resets: FIX count"]
                and timestamp(row.get("created_at")) > since):
            return True
    return False


def evidence(comments, runs, *, tier, since, branch, head, workflow):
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
