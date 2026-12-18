"""The ticket journal: dated lines a coder's session appends to progress.md for the next coder to read."""

import os
from datetime import datetime, timezone
from pathlib import Path

HEADING = "## Journal"
BRIEF_LINES = 12


def progress_file(project, issue):
    return Path(project) / "roadmap" / "tickets" / str(issue) / "progress.md"


def session_progress(issue, role):
    project = os.environ.get("FLEET_PROJECT")
    return progress_file(project, issue) if role == "coder" and project else None


def entry(text, now=None):
    stamp = (now or datetime.now(timezone.utc)).strftime("%Y-%m-%d %H:%MZ")
    return f"- {stamp} {' '.join(text.split())}"


def append(path, text, *, now=None):
    line = entry(text, now)
    try:
        current = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        current = ""
    lines = current.splitlines()
    previous = entries(current)
    if previous and previous[-1].split(" ", 3)[3:] == line.split(" ", 3)[3:]:
        return False
    if HEADING not in lines:
        prefix = current + ("\n" if current and not current.endswith("\n") else "") + ("\n" if current else "")
        updated = f"{prefix}{HEADING}\n\n{line}\n"
    else:
        start = lines.index(HEADING) + 1
        end = next((index for index in range(start, len(lines)) if lines[index].startswith("#")), len(lines))
        while end > start and not lines[end - 1].strip():
            end -= 1
        if end == start:
            lines.insert(end, "")
            end += 1
        updated = "\n".join([*lines[:end], line, *lines[end:]]) + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(updated, encoding="utf-8")
    return True


def entries(text):
    found, inside = [], False
    for line in text.splitlines():
        if line.startswith("#"):
            inside = line.strip() == HEADING
        elif inside and line.startswith("- "):
            found.append(line)
    return found


def tail(text):
    return entries(text)[-BRIEF_LINES:]
