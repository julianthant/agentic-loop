import json
import os
import sys
from math import isfinite
from numbers import Real
from tempfile import NamedTemporaryFile

from .project import Sample

NAME = "tracking-snapshot.json"
VERSION = 2
SAVE_EVERY = 30
ANSWERS = ("issues", "issue_details", "comments")
PROCESS_LOCAL = ("card_revision", "detail_poll_start")


class SnapshotError(ValueError):
    pass


def fail(path, expected):
    raise SnapshotError(f"{path or 'file'} is not {expected}")


def number(value, path):
    try:
        usable = isinstance(value, Real) and not isinstance(value, bool) and isfinite(value)
    except OverflowError:
        usable = False
    if not usable:
        fail(path, "a number")


def integer(value, path):
    if type(value) is not int:
        fail(path, "an integer")


def text(value, path):
    if not isinstance(value, str):
        fail(path, "text")


def flag(value, path):
    if not isinstance(value, bool):
        fail(path, "true or false")


def nullable(check):
    def nullable_check(value, path):
        if value is not None:
            check(value, path)
    return nullable_check


def items(check):
    def list_check(value, path):
        if not isinstance(value, list):
            fail(path, "a list")
        for index, item in enumerate(value):
            check(item, f"{path}[{index}]")
    return list_check


def record(required=None, optional=None, *, closed=False):
    required, optional = required or {}, optional or {}

    def record_check(value, path):
        if not isinstance(value, dict):
            fail(path, "an object")
        if missing := sorted(required.keys() - value.keys()):
            fail(f"{path}.{missing[0]}", "present")
        if closed and (unknown := sorted(value.keys() - required.keys() - optional.keys())):
            fail(f"{path}.{unknown[0]}", "a known field")
        for key, check in (required | optional).items():
            if key in value:
                check(value[key], f"{path}.{key}")
    return record_check


def numbered(check):
    def pair_check(value, path):
        if not isinstance(value, list) or len(value) != 2:
            fail(path, "a [number, value] pair")
        integer(value[0], f"{path}[0]")
        check(value[1], f"{path}[1]")
    return items(pair_check)


def link(*states):
    def state(value, path):
        if value not in states:
            fail(path, " or ".join(states))
    return record({"number": integer, "state": state, "repository": record({"nameWithOwner": text})}, {"url": text})


def answer(data):
    return record({"last_good_at": number, "data": data}, closed=True)


NAMED = nullable(record({"name": text}))
TEXT_FIELD = nullable(record({"text": text}))
ISSUE_LINK = link("OPEN", "CLOSED")
PULL_LINK = link("OPEN", "CLOSED", "MERGED")
CARD = record({"id": text}, {"isArchived": flag, "project": nullable(record()), "status": NAMED, "stage": NAMED,
                             "area": NAMED, "step": TEXT_FIELD, "agent": TEXT_FIELD})
ISSUE = record({"number": integer, "node_id": text}, {
    "title": text, "state": text, "body": nullable(text), "labels": items(record({"name": text})),
    "milestone": nullable(record()), "user": nullable(record()), "type": nullable(record()),
    "updated_at": nullable(text), "created_at": nullable(text),
})
DETAILS = record({
    "cards": items(CARD), "pull_requests": items(PULL_LINK), "parent": nullable(ISSUE_LINK),
    "sub_issues": items(ISSUE_LINK), "blocked_by": items(ISSUE_LINK),
}, {"blocked_by_stale": flag}, closed=True)
COMMENT = record({"id": integer, "body": text}, {
    "author_association": text, "created_at": nullable(text), "updated_at": nullable(text),
    "user": nullable(record()),
})
SCHEMA = record({
    "version": integer, "repository": text,
    "issues": answer(items(ISSUE)),
    "issue_details": answer(numbered(DETAILS)),
    "comments": answer(numbered(items(COMMENT))),
}, closed=True)


def dump(repository, issues, details, comments):
    return {
        "version": VERSION,
        "repository": repository,
        "issues": {"last_good_at": issues.last_good_at, "data": list(issues.data.values())},
        "issue_details": {"last_good_at": details.last_good_at, "data": [
            [key, {field: value for field, value in row.items() if field not in PROCESS_LOCAL}]
            for key, row in details.data.items()
        ]},
        "comments": {"last_good_at": comments.last_good_at,
                     "data": [[key, rows] for key, rows in comments.data.items()]},
    }


def parse(payload, repository):
    try:
        raw = json.loads(payload)
    except (ValueError, RecursionError) as error:
        raise SnapshotError("unreadable JSON") from error
    if not isinstance(raw, dict) or raw.get("version") != VERSION:
        raise SnapshotError(f"schema version is not {VERSION}")
    if raw.get("repository") != repository:
        raise SnapshotError("written for another repository")
    SCHEMA(raw, "")
    issues = {row["number"]: row for row in raw["issues"]["data"]}
    details = dict(raw["issue_details"]["data"])
    comments = dict(raw["comments"]["data"])
    if (len(issues) != len(raw["issues"]["data"]) or len(details) != len(raw["issue_details"]["data"])
            or len(comments) != len(raw["comments"]["data"])):
        raise SnapshotError("an issue number repeats")
    if details.keys() != issues.keys():
        raise SnapshotError("issue details do not match the issue list")
    return {"issues": (issues, raw["issues"]["last_good_at"]),
            "issue_details": (details, raw["issue_details"]["last_good_at"]),
            "comments": (comments, raw["comments"]["last_good_at"])}


def read(path, repository):
    try:
        payload = path.read_text()
    except FileNotFoundError as error:
        raise SnapshotError("no snapshot file") from error
    except (OSError, UnicodeError) as error:
        raise SnapshotError(f"unreadable: {type(error).__name__}") from error
    return parse(payload, repository)


def write(path, snapshot):
    payload = json.dumps(snapshot, allow_nan=False, separators=(",", ":"))
    with NamedTemporaryFile("w", dir=path.parent, prefix=f".{path.name}.", suffix=".tmp", delete=False) as file:
        temporary = file.name
        try:
            file.write(payload)
            file.flush()
            os.fsync(file.fileno())
        except BaseException:
            file.close()
            os.unlink(temporary)
            raise
    try:
        os.replace(temporary, path)
    except BaseException:
        os.unlink(temporary)
        raise


def load(project, repository, path, log):
    project.snapshot_path = path
    try:
        answers = read(path, repository)
    except SnapshotError as error:
        log(f"fleet serve: tracking snapshot {path} unusable ({error}); cold start for {repository}")
        return
    project.answers = {name: Sample(data, at) for name, (data, at) in answers.items()}


def save(project, repository, answers, now, log):
    if (project.snapshot_path is None or any(sample.error or sample.last_good_at is None for sample in answers)
            or project.saved_at is not None and now - project.saved_at < SAVE_EVERY):
        return
    try:
        write(project.snapshot_path, dump(repository, *answers))
    except (OSError, ValueError, TypeError) as error:
        message = f"fleet serve: could not save tracking snapshot {project.snapshot_path}: {error}"
        if message != project.save_error:
            log(message)
        project.save_error = message
        return
    project.saved_at, project.save_error = now, None


def log_line(line):
    print(line, file=sys.stderr, flush=True)
