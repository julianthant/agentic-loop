"""Finds task material that closed issues left in a project's work folder."""

from datetime import datetime
from pathlib import Path

from fleet.finish import parse_title, remove_inside

GRACE = 24 * 60 * 60
KEPT = {"operations.md", "specs", "evidence", "handoffs", "research", "verify"}


def closed_at(row):
    try:
        return datetime.fromisoformat(row["closed_at"]).timestamp()
    except (KeyError, TypeError, ValueError):
        return None


def sweep(root, work_dir, rows, now, *, act=True):
    """List evidence folders of closed issues, loose paths, and with act delete the folders closed over GRACE ago.

    Returns closed (every matched closed folder), removed (deleted just now), strays and errors. A folder whose
    issue is open or not in rows is left alone. shortcut: rows is tracking's recent page, so evidence of an issue
    older than that page is never matched; add a title lookup to tracking to cover it.
    """
    work = Path(root) / work_dir
    result = {"closed": [], "removed": [], "strays": [], "errors": []}
    if not work_dir or not work.is_dir():
        return result
    issues = {}
    for row in rows:
        if parsed := parse_title(row.get("title")):
            issues.setdefault(parsed, []).append(row)
    for folder in sorted(work.glob("evidence/*/*/")):
        matching = issues.get((folder.parent.name, folder.name), [])
        if not matching or any(row.get("state") != "closed" for row in matching):
            continue
        name = str(folder.relative_to(root))
        result["closed"].append(name)
        times = [closed_at(row) for row in matching]
        if act and all(time is not None and now - time > GRACE for time in times):
            try:
                remove_inside(root, folder)
                result["removed"].append(name)
            except OSError as error:
                result["errors"].append(str(error))
    result["strays"] = [str(path.relative_to(root)) for path in sorted(work.iterdir()) if path.name not in KEPT]
    return result
