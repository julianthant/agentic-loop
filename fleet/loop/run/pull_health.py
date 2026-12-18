from math import inf, nextafter

PREFIX = "pull:"
PULLED = ("fast-forwarded", "up to date")
SHOWN_AFTER = 2


def pull_key(repository):
    return f"{PREFIX}{repository}"


def next_record(previous, repository, branch, outcome, now):
    streak = (previous or {}).get("blocked", 0)
    if outcome.state in PULLED and not streak:
        return None
    blocked = 0 if outcome.state in PULLED else streak + 1
    at = max(now, nextafter(previous["checked_at"], inf)) if previous else now
    return {"checked_at": at, "repository": repository, "branch": branch, "state": outcome.state,
            "changed": outcome.changed, "blocked": blocked}


def reason(record):
    if record["state"] == "skipped: local changes" and record.get("changed"):
        return f"{record['changed']} changed file{'s' if record['changed'] != 1 else ''}"
    return ": ".join(record["state"].split(": ")[:2])


def blocked_checkouts(records, repositories):
    rows = (records.get(pull_key(repository)) or {} for repository in sorted(repositories))
    return [{"repository": row["repository"], "branch": row["branch"], "reason": reason(row), "blocked": row["blocked"]}
            for row in rows if row.get("blocked", 0) >= SHOWN_AFTER]
