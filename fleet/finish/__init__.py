"""What a finished ticket leaves in a project's task material, and the paths that hold it."""

import re
import shutil
from pathlib import Path

NAME = r"[\w.-]+"
TITLE = re.compile(rf"^({NAME}) / ({NAME}):")


def parse_title(title):
    """Return (feature, lane) from a ticket title `<feature> / <lane>: ...`, or None."""
    match = TITLE.match(title or "")
    return match.groups() if match and not {".", ".."} & set(match.groups()) else None


def remove_material(root, work_dir, number, title, rows):
    """Delete ticket number's progress folder and evidence, and the feature's spec once no other ticket of it is open.

    rows are the repository's issue rows. Returns the removed paths; a project without work_dir is untouched.
    """
    if not work_dir:
        return []
    root, removed = Path(root), []
    parsed = parse_title(title)
    targets = [root / "roadmap" / "tickets" / str(number)]
    if parsed:
        feature, lane = parsed
        targets.append(root / work_dir / "evidence" / feature / lane)
        others = [row for row in rows if row.get("number") != number and row.get("state") == "open"
                  and (parse_title(row.get("title")) or ("",))[0] == feature]
        if not others:
            targets.append(root / work_dir / "specs" / f"{feature}.md")
    for path in targets:
        if path.is_dir():
            shutil.rmtree(path)
        elif path.is_file():
            path.unlink()
        else:
            continue
        removed.append(path)
    if parsed:
        try:
            (root / work_dir / "evidence" / parsed[0]).rmdir()  # only when empty
        except OSError:
            pass
    return removed
