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
PATH_LIMIT = 1024
TITLE_NAME = 200
BODY_LIMIT = 65536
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


def _outcome(entry):
    flaky = "flaky, " if entry["status"] == "flaky" else ""
    return f"{flaky}first run: fail, rerun: {entry['rerun']['status']}"


def outcomes(entries):
    return [f"- `{entry['path']}`: {_outcome(entry)}" for entry in entries]


def _merge_lines(green, red, merges, listed):
    if not merges:
        return ["- unknown"]
    if listed:
        return [f"- {sha}" for sha in merges]
    command = f"git log --first-parent --merges --format=%H {green}..{red}"
    return [f"{len(merges)} merges, too many to list here. `{command}` lists them all."]


def _evidence(entries, listed):
    spans = {}
    for entry in entries:
        found = (entry["last_green_sha"] or "unknown", entry["first_red_sha"], tuple(entry["merges"] or ()))
        spans.setdefault(found, []).append(entry)
    return [line for (green, red, merges), rows in spans.items()
            for line in ("", f"Suspect merges after last green {green} through first red {red}:",
                         *_merge_lines(green, red, merges, listed), "",
                         *(f"Runner key: {key(row)} `{row['path']}`: {_outcome(row)}" for row in rows))]


def _single(suite, name, default):
    value = suite.get(name, default)
    if value and value.splitlines() != [value]:
        raise TicketRefused(f"'full_suite.{name}' must be one line")
    return value


def _shown(path):
    return path if PLAIN_PATH.fullmatch(path) else f"`{path}`"


def ticket(entries, identity, *, root, run, suite, log_link):
    paths = [entry["path"] for entry in entries]
    flaky = " (flaky)" if all(entry["status"] == "flaky" for entry in entries) else ""
    module = pointed_module(root, run["sha"], entries[0]["error"], paths)
    reading = summary(root, run["sha"], entries[0]["error"])
    owned = ", ".join(map(_shown, paths + ([module] if module else [])))

    def render(listed):
        return "\n".join((
            f"# runner-red / {PurePosixPath(paths[0]).name[:TITLE_NAME]}{flaky}",
            "",
            "Outcome: no red file listed in this Bug fails the full suite.",
            "Stop when: every red file listed in this Bug is green on a later full-suite run.",
            f"Owned paths: {owned}",
            f"Branch: `task/runner-red/{key(entries[0])}-{identity}`",
            "Checks: the project's task CI on the pushed SHA.",
            f"Milestone: {_single(suite, 'milestone', '')}",
            f"Parent: {_single(suite, 'parent', 'none')}",
            "Blocked by: none",
            "Skills: diagnose, tdd, done-check, pr",
            "Tier: normal",
            "Kind: backend",
            "Gate: none",
            *_evidence(entries, listed),
            "",
            "First error, summarized. The run log has the full text.",
            reading,
            "",
            log_link,
            "",
            f"<!-- fleet-runner:{run['id']}:create:{identity} -->",
        ))

    body = render(True)
    if len(body) > BODY_LIMIT:
        body = render(False)
    if len(body) > BODY_LIMIT:
        raise TicketRefused(f"the body is {len(body)} characters, over GitHub's limit of {BODY_LIMIT}")
    return body
