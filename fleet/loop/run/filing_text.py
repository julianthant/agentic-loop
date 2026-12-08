import builtins
import re
from hashlib import sha256
from pathlib import PurePosixPath

from fleet.github.checkout import git
from fleet.github.tickets import TicketRefused

PLAIN_PATH = re.compile(r"[\w+./-]+")
UNSAFE = frozenset("`,<>\\")
TOKEN = re.compile(r"\w[\w./\\-]*")
FRAME = re.compile(r'File "([^"\r\n]+)"')
PATH_LIMIT = 4096
TITLE_NAME = 200
SHOWN_ITEMS = 50
SHOWN_CHARACTERS = 6000
SHOWN_MERGES = 100
SHOWN_SPANS = 20
PAGE_CHARACTERS = 30000
ERROR_TYPES = frozenset(name for name, value in vars(builtins).items()
                        if isinstance(value, type) and issubclass(value, BaseException))


def safe(path):
    return (path == path.strip() and path.isprintable() and not UNSAFE & set(path)
            and not {"", ".", ".."} & set(path.split("/")))


def refuse_path():
    raise TicketRefused("a result path is not a normalized path of a file at the tested commit")


def digest(value):
    return sha256(value.encode(errors="replace")).hexdigest()[:16]


def key(entry):
    return digest(f"{entry['path']}\0{entry['error']}")


def tracked(root, sha, name):
    return len(name) < PATH_LIMIT and safe(name) and git(root, "cat-file", "-t", f"{sha}:{name}") == (0, "blob")


def pointed_module(root, sha, error, red=()):
    found = None
    frames = {match.span(1): match[1] for match in FRAME.finditer(error)}
    bare = {match.span(): match[0] for match in TOKEN.finditer(error)
            if not any(start <= match.start() < end for start, end in frames)}
    for _, token in sorted((frames | bare).items()):
        if "/" not in token and "." not in token:
            continue
        parts = token.replace("\\", "/").rstrip("./").split("/")
        if len(parts) > 1:
            candidates = ["/".join(parts[start:]) for start in range(len(parts) - 1)]
        else:
            dotted = parts[0].split(".")
            candidates = [parts[0], *("/".join(dotted[:end]) + ".py" for end in range(len(dotted), 1, -1))]
        match = next((name for name in candidates if tracked(root, sha, name)), None)
        if match and match not in red:
            found = match
    return found


def summary(root, sha, error):
    types = dict.fromkeys(word for word in re.findall(r"\w+", error) if word in ERROR_TYPES)
    module = pointed_module(root, sha, error)
    return "\n".join((
        f"- Error types: {', '.join(types) or 'none recognized'}",
        f"- Points at: {f'`{module}`' if module else 'no repository module'}",
        f"- Error fingerprint: {digest(error)}",
    ))


def outcomes(entries):
    return [f"- `{entry['path']}`: {'flaky, ' if entry['status'] == 'flaky' else ''}"
            f"first run: fail, rerun: {entry['rerun']['status']}" for entry in entries]


def pages(lines):
    found, page, used = [], [], 0
    for line in lines:
        if page and used + len(line) > PAGE_CHARACTERS:
            found.append("\n".join(page))
            page, used = [], 0
        page.append(line)
        used += len(line) + 1
    return found + (["\n".join(page)] if page else [])


def _spans(entries):
    found = {}
    for entry in entries:
        span = (entry["last_green_sha"] or "unknown", entry["first_red_sha"], tuple(entry["merges"] or ()))
        found.setdefault(span, []).append(entry)
    return found


def _merges(entries):
    return list(dict.fromkeys(sha for entry in entries for sha in entry["merges"] or ()))


def _shown_entries(entries):
    used = 0
    for count, entry in enumerate(entries):
        used += len(entry["path"])
        if count and (count == SHOWN_ITEMS or used > SHOWN_CHARACTERS):
            return entries[:count]
    return entries


def truncated(entries):
    return (len(_shown_entries(entries)) < len(entries) or len(_merges(entries)) > SHOWN_MERGES
            or len(_spans(entries)) > SHOWN_SPANS)


def listing(entries):
    return [line for (green, red, merges), rows in _spans(entries).items()
            for line in (f"Suspect merges after last green {green} through first red {red}:",
                         *([f"- {sha}" for sha in merges] or ["- unknown"]), "Files:", *outcomes(rows))]


def _single(suite, name, default):
    value = suite.get(name, default)
    if value and value.splitlines() != [value]:
        raise TicketRefused(f"'full_suite.{name}' must be one line")
    return value


def _shown(path):
    return path if PLAIN_PATH.fullmatch(path) else f"`{path}`"


def ticket(entries, identity, *, root, run, suite, log_link):
    paths = [entry["path"] for entry in entries]
    shown = _shown_entries(entries)
    hidden = len(entries) - len(shown)
    more = f" and {hidden} more files listed in this Bug's comments" if hidden else ""
    names = ", ".join(f"`{entry['path']}`" for entry in shown) + more
    verb = "is" if len(paths) == 1 else "are"
    flaky = " (flaky)" if all(entry["status"] == "flaky" for entry in entries) else ""
    module = pointed_module(root, run["sha"], entries[0]["error"], paths)
    owned = [entry["path"] for entry in shown] + ([module] if module else [])
    merges = _merges(entries)
    spans = list(dict.fromkeys((green, red) for green, red, _ in _spans(entries)))
    complete = ["The comments list every file with its rerun outcome and suspect merges."]
    return "\n".join((
        f"# runner-red / {PurePosixPath(paths[0]).name[:TITLE_NAME]}{flaky}",
        "",
        f"Outcome: {names} {verb} no longer red in the full suite.",
        f"Stop when: {names} {verb} green on a later full-suite run.",
        f"Owned paths: {', '.join(map(_shown, owned))}{more}",
        f"Branch: `task/runner-red/{key(entries[0])}-{identity}`",
        "Checks: the project's task CI on the pushed SHA.",
        f"Milestone: {_single(suite, 'milestone', '')}",
        f"Parent: {_single(suite, 'parent', 'none')}",
        "Blocked by: none",
        "Skills: diagnose, tdd, done-check, pr",
        "Tier: normal",
        "Kind: backend",
        "Gate: none",
        "",
        *(f"Suspect merges: after last green {green} through first red {red}." for green, red in spans[:SHOWN_SPANS]),
        *([f"- {sha}" for sha in merges[:SHOWN_MERGES]] or ["- unknown"]),
        "",
        *outcomes(shown),
        *(complete if truncated(entries) else []),
        "",
        "First error, summarized. The run log has the full text.",
        summary(root, run["sha"], entries[0]["error"]),
        "",
        log_link,
        "",
        *(f"Runner key: {key(entry)} `{entry['path']}`" for entry in shown),
        f"<!-- fleet-runner:{run['id']}:create:{identity} -->",
    ))
