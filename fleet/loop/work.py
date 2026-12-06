"""Finds task material that closed issues left in a project's work folder."""

import shutil
from datetime import datetime
from pathlib import Path

from fleet.finish import parse_title

GRACE = 24 * 60 * 60
KEPT = {"operations.md", "specs", "evidence", "handoffs", "research", "verify"}


def closed_at(row):
    try:
        return datetime.fromisoformat(row["closed_at"]).timestamp()
    except (KeyError, TypeError, ValueError):
        return None


def sweep(root, work_dir, rows, now, *, act=True):
    """Return (removed, strays): evidence folders of issues closed over GRACE ago, deleted when act, and loose paths.

    Strays are only reported. A folder whose issue is open, recently closed or unknown is left alone.
    """
    work = Path(root) / work_dir
    if not work_dir or not work.is_dir():
        return [], []
    issues = {}
    for row in rows:
        if parsed := parse_title(row.get("title")):
            issues.setdefault(parsed, []).append(row)
    removed = []
    for folder in sorted(work.glob("evidence/*/*/")):
        matching = issues.get((folder.parent.name, folder.name), [])
        times = [closed_at(row) if row.get("state") == "closed" else None for row in matching]
        if matching and all(time is not None and now - time > GRACE for time in times):
            if act:
                shutil.rmtree(folder)
            removed.append(str(folder.relative_to(root)))
    strays = [str(path.relative_to(root)) for path in sorted(work.iterdir()) if path.name not in KEPT]
    return removed, strays
