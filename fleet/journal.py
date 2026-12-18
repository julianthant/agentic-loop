"""The ticket journal: dated lines a coder's session appends to progress.md for the next coder to read."""

import os
import re
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from fleet.loop.escalation import timestamp, trusted

HEADING = "## Journal"
BRIEF_LINES = 12
HANDBACK_PREFIX = "Done (pushed): "
COMMIT_SHA = re.compile(r"[0-9a-f]{40}")
HANDBACK_LINE = re.compile(r"^- (\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}Z) Done \(pushed\): ([0-9a-f]{40})$")
MAP_HEADING = re.compile(r"#+\s*ruling map\s*", re.IGNORECASE)
MAP_ENTRY = re.compile(r"\s*[-*]?\s*(Acceptance|Ruling)\s+(\d+)\s*:(.*)", re.IGNORECASE)
LINK = re.compile(r"https?://\S+")
HOST = re.compile(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)*")


def progress_file(project, issue):
    return Path(project) / "roadmap" / "tickets" / str(issue) / "progress.md"


def session_progress(issue, role):
    project = os.environ.get("FLEET_PROJECT")
    return progress_file(project, issue) if role == "coder" and project else None


def _utc(now):
    current = now or datetime.now(timezone.utc)
    return current.astimezone(timezone.utc) if current.tzinfo is not None else current


def entry(text, now=None, *, seconds=False):
    fmt = "%Y-%m-%d %H:%M:%SZ" if seconds else "%Y-%m-%d %H:%MZ"
    stamp = _utc(now).strftime(fmt)
    return f"- {stamp} {' '.join(text.split())}"


def append(path, text, *, now=None, seconds=False):
    line = entry(text, now, seconds=seconds)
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


def record_handback(path, sha, *, now=None):
    if not isinstance(sha, str) or not COMMIT_SHA.fullmatch(sha):
        raise ValueError("expected a full commit SHA")
    return append(path, f"{HANDBACK_PREFIX}{sha}", now=now, seconds=True)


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


def handbacks(text):
    found = []
    for line in entries(text):
        if match := HANDBACK_LINE.fullmatch(line):
            try:
                at = datetime.strptime(match[1], "%Y-%m-%d %H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
            except ValueError:
                continue
            found.append((at, match[2]))
    return found


def last_handback(text):
    found = handbacks(text)
    return found[-1] if found else None


def ruling_map(progress):
    found, inside = {}, False
    for line in progress.splitlines():
        if line.startswith("#"):
            inside = bool(MAP_HEADING.fullmatch(line.strip()))
        elif inside and (match := MAP_ENTRY.fullmatch(line)):
            found[(match[1].capitalize(), int(match[2]))] = match[3]
    return found


def usable_link(link):
    try:
        parsed = urlsplit(link)
        host = parsed.hostname
        _ = parsed.port
    except ValueError:
        return False
    return bool(host and HOST.fullmatch(host))


def summary(text, limit=160):
    return text if len(text) <= limit else text[:limit - 1] + "…"


def trusted_rulings(comments):
    return [row for row in trusted(comments or ()) if row["body"].lstrip().startswith("Ruling:")]


def ruling_changed_at(row):
    created = timestamp(row.get("created_at"))
    updated_raw = row.get("updated_at")
    if updated_raw is not None and updated_raw != "":
        updated = timestamp(updated_raw)
        if updated == 0:
            return 0
        return max(created, updated) if created else 0
    return created


def ruling_since(row, since):
    if since is None:
        return True
    at = ruling_changed_at(row)
    return at == 0 or at >= since


def ruling_text(row):
    return row["body"].lstrip().removeprefix("Ruling:").strip().partition("\n")[0]
