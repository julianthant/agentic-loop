import json
import os
import sys
from numbers import Real
from tempfile import NamedTemporaryFile

NAME = "tracking-snapshot.json"
VERSION = 1
SAVE_EVERY = 30
PAIRS, TUPLE = "__pairs__", "__tuple__"


class SnapshotError(ValueError):
    pass


def encode(value):
    if isinstance(value, dict):
        if all(isinstance(key, str) for key in value) and not {PAIRS, TUPLE} & value.keys():
            return {key: encode(item) for key, item in value.items()}
        return {PAIRS: [[encode(key), encode(item)] for key, item in value.items()]}
    if isinstance(value, tuple):
        return {TUPLE: [encode(item) for item in value]}
    if isinstance(value, list):
        return [encode(item) for item in value]
    return value


def decode(value):
    if isinstance(value, list):
        return [decode(item) for item in value]
    if not isinstance(value, dict):
        return value
    if value.keys() == {PAIRS}:
        if not isinstance(value[PAIRS], list) or any(not isinstance(pair, list) or len(pair) != 2
                                                     for pair in value[PAIRS]):
            raise SnapshotError("invalid key pairs")
        return {_key(decode(key)): decode(item) for key, item in value[PAIRS]}
    if value.keys() == {TUPLE}:
        if not isinstance(value[TUPLE], list):
            raise SnapshotError("invalid tuple")
        return tuple(decode(item) for item in value[TUPLE])
    return {key: decode(item) for key, item in value.items()}


def _key(key):
    try:
        hash(key)
    except TypeError as error:
        raise SnapshotError("invalid key") from error
    return key


def _time(value, name):
    if value is None or (isinstance(value, Real) and not isinstance(value, bool)):
        return value
    raise SnapshotError(f"invalid {name}")


def _entry(entry, name):
    if not isinstance(entry, dict) or not isinstance(entry.get("data"), dict):
        raise SnapshotError(f"invalid {name}")
    at = _time(entry.get("last_good_at"), f"{name} time")
    if at is None:
        raise SnapshotError(f"invalid {name} time")
    return entry["data"], at, _time(entry.get("duration_seconds"), f"{name} duration")


def _feed(feed, name):
    if not isinstance(feed, dict) or not isinstance(feed.get("since"), str):
        raise SnapshotError(f"invalid {name} cursor")
    full_at = _time(feed.get("full_at"), f"{name} reconcile time")
    if full_at is None:
        raise SnapshotError(f"invalid {name} reconcile time")
    return feed["since"], full_at, feed.get("recovering") is True


def _numbered(data, name, rows):
    if any(type(key) is not int or not rows(value) for key, value in data.items()):
        raise SnapshotError(f"invalid {name} rows")


def _dicts(value, check):
    return isinstance(value, list) and all(isinstance(row, dict) and check(row) for row in value)


def _link(row):
    repository = row.get("repository")
    return (type(row.get("number")) is int and isinstance(row.get("state"), str)
            and isinstance(repository, dict) and isinstance(repository.get("nameWithOwner"), str))


def _issue_row(value):
    return (isinstance(value, dict) and isinstance(value.get("body"), (str, type(None)))
            and (value.get("labels") is None or _dicts(value["labels"], lambda label: True)))


def _detail_row(value):
    if not isinstance(value, dict) or not isinstance(value.get("detail_poll_start", 0), Real):
        return False
    if isinstance(value.get("detail_poll_start"), bool):
        return False
    checks = {"cards": lambda card: isinstance(card.get("id"), str), "pull_requests": _link,
              "blocked_by": _link, "sub_issues": _link}
    return all(name not in value or _dicts(value[name], check) for name, check in checks.items())


def _comment_rows(value):
    return isinstance(value, list) and all(isinstance(row, dict) and type(row.get("id")) is int
                                           and isinstance(row.get("body"), str) for row in value)


def dump(repository, samples, comments, feeds):
    return {
        "version": VERSION,
        "repository": repository,
        "samples": {name: {"data": encode(data), "last_good_at": at, "duration_seconds": duration}
                    for name, (data, at, duration) in samples.items()},
        "comments": None if comments is None else {"data": encode(comments[0]), "last_good_at": comments[1]},
        "feeds": {name: {"since": since, "full_at": full_at, "recovering": recovering}
                  for name, (since, full_at, recovering) in feeds.items()},
    }


def parse(text, repository, sources):
    try:
        raw = json.loads(text)
    except (ValueError, RecursionError) as error:
        raise SnapshotError("unreadable JSON") from error
    if not isinstance(raw, dict) or raw.get("version") != VERSION:
        raise SnapshotError(f"schema version is not {VERSION}")
    if raw.get("repository") != repository:
        raise SnapshotError("written for another repository")
    try:
        loaded = decode(raw)
    except RecursionError as error:
        raise SnapshotError("nested too deeply") from error
    try:
        return _validated(loaded, sources)
    except (TypeError, KeyError, AttributeError) as error:
        raise SnapshotError(f"invalid structure: {type(error).__name__}") from error


def _validated(loaded, sources):
    samples = loaded.get("samples")
    feeds = loaded.get("feeds")
    if not isinstance(samples, dict) or not samples.keys() <= set(sources) or not isinstance(feeds, dict):
        raise SnapshotError("invalid sources")
    samples = {name: _entry(entry, name) for name, entry in samples.items()}
    comments = loaded.get("comments")
    comments = None if comments is None else _entry(comments, "comments")[:2]
    if not feeds.keys() <= {"comments", "issues"}:
        raise SnapshotError("invalid cursors")
    feeds = {name: _feed(feed, name) for name, feed in feeds.items()}
    if "comments" in feeds and comments is None or "issues" in feeds and "issues" not in samples:
        raise SnapshotError("cursor without its data")
    if "issues" in samples:
        _numbered(samples["issues"][0], "issues", _issue_row)
    for name in ("pulls", "runs", "milestones", "heads"):
        if name in samples and not all(isinstance(value, str if name == "heads" else dict)
                                       for value in samples[name][0].values()):
            raise SnapshotError(f"invalid {name} rows")
    if "issue_details" in samples:
        data, at, duration = samples["issue_details"]
        _numbered(data, "issue_details", _detail_row)
        samples["issue_details"] = ({number: {key: value for key, value in row.items() if key != "card_revision"}
                                     for number, row in data.items()}, at, duration)
    if comments is not None:
        _numbered(comments[0], "comments", _comment_rows)
    return samples, comments, feeds


def read(path, repository, sources):
    try:
        text = path.read_text()
    except FileNotFoundError as error:
        raise SnapshotError("no snapshot file") from error
    except (OSError, UnicodeError) as error:
        raise SnapshotError(f"unreadable: {type(error).__name__}") from error
    return parse(text, repository, sources)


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


def log_line(line):
    print(line, file=sys.stderr, flush=True)
