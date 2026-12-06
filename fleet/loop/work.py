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


def sweep(root, work_dir, lookup, now, *, act=True):
    """List evidence folders of closed issues, loose paths, and with act delete the folders closed over GRACE ago.

    Returns closed (every matched closed folder), removed (deleted just now), strays and errors.
    A folder is left alone unless lookup confirms that every matching issue has closed.
    """
    work = Path(root) / work_dir
    result = {"closed": [], "removed": [], "strays": [], "errors": []}
    if not work_dir or not work.is_dir():
        return result
    for folder in sorted(work.glob("evidence/*/*/")):
        lane = (folder.parent.name, folder.name)
        prefix = f"{lane[0]} / {lane[1]}:"
        if parse_title(prefix) != lane:
            continue
        try:
            matching = lookup(prefix)
        except OSError as error:
            result["errors"].append(str(error))
            continue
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
