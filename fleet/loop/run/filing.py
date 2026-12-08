import builtins
import re
from hashlib import sha256
from pathlib import PurePosixPath
from uuid import uuid4

from fleet.github.checkout import git
from fleet.github.client import GitHub, GitHubError
from fleet.github.tickets import (
    TicketFailed, TicketRefused, create_ticket, issue_receipt, open_issues, parse,
)
from fleet.loop.run.inputs import TrackingError
from fleet.store.runs import (
    bug_tickets, filed_steps, finish_filing, forget_bug, forget_intent, mark_filed, save_bug, unfiled_runs,
)

LABEL = "auto-filed"
ORIGIN = re.compile(r"<!-- fleet-runner:([0-9a-f]{32}):create:([0-9a-f]{12}) -->")
PLAIN_PATH = re.compile(r"[\w+./-]+")
UNSAFE = frozenset("`,<>\\")
TOKEN = re.compile(r"\w[\w./\\-]*")
FRAME = re.compile(r'File "([^"\r\n]+)"')
PATH_LIMIT = 4096
TITLE_NAME = 200
SHOWN_ITEMS = 50
SHOWN_CHARACTERS = 6000
UPDATE_CHARACTERS = 30000
SHOWN_MERGES = 100
ERROR_TYPES = frozenset(name for name, value in vars(builtins).items()
                        if isinstance(value, type) and issubclass(value, BaseException))


def file_bugs(loop, project, config):
    database = project.database
    runs = unfiled_runs(database)
    if not runs and not bug_tickets(database):
        return
    _sync(loop, project)
    failures, waiting = [], set()
    for run in runs:
        paths = _paths(run["comparison"])
        if paths & waiting:
            waiting |= paths
            continue
        filing = _Filing(loop, project, config, run)
        filing.file()
        if filing.failures:
            failures += filing.failures
            waiting |= paths
        else:
            finish_filing(database, run["id"])
    if failures:
        raise GitHubError("; ".join(failures))


def _paths(comparison):
    return {row["path"] for row in comparison["newly_red"] + comparison["still_red"]} | set(comparison["newly_green"])


def _sync(loop, project):
    repo, database = project.repository, project.database
    rows = {row["number"]: row for row in loop.tracking.issues(repo)}
    for issue, stage in {(bug["issue"], bug["stage"]) for bug in bug_tickets(database) if bug["issue"]}:
        row = rows.get(issue)
        if row is None or _gone(row, stage):
            try:
                row = loop.tracking.fresh_issue(repo, issue)
            except TrackingError:
                continue
        if _gone(row, stage):
            forget_bug(database, issue)


def _gone(row, stage):
    return row.get("state") != "open" or stage != "created" and not _labelled(row)


def _labelled(row):
    return LABEL in {label["name"] for label in row.get("labels") or []}


class _Filing:
    def __init__(self, loop, project, config, run):
        self.loop, self.project, self.config, self.run = loop, project, config, run
        self.repo, self.database = project.repository, project.database
        self.done = filed_steps(self.database, run["id"])
        self.failures = []
        self.github = GitHub()

    def file(self):
        comparison = self.run["comparison"]
        groups = {}
        for entry in comparison["newly_red"]:
            if entry["status"] not in ("confirmed", "flaky"):
                continue
            if _safe(entry["path"]):
                cause = ("error", entry["error"]) if entry["error"] else ("path", entry["path"])
                groups.setdefault(cause, []).append(entry)
            else:
                self._step(f"path:{_digest(entry['path'])}", _refuse_path)
        for cause, entries in groups.items():
            self._step(f"new:{_digest(chr(0).join(cause))}", lambda entries=entries: self._file_group(entries))
        sha = self.run["sha"]
        still = {row["path"]: row["error"] for row in comparison["still_red"]}
        for issue, paths in self._open_tickets(still).items():
            blocks = [f"`{path}`\n{self._summary(still[path])}" for path in _shortened(paths)]
            blocks = _shortened(blocks, UPDATE_CHARACTERS)
            text = "\n\n".join(blocks) + self._rest(len(paths) - len(blocks))
            self._comment(f"red:{issue}", issue, f"Still red at {sha}.\n\n{text}\n\n{self._log_link()}")
        for issue, paths in self._open_tickets(set(comparison["newly_green"])).items():
            shown = _shortened(paths)
            text = "\n".join(f"- `{path}`" for path in shown) + self._rest(len(paths) - len(shown))
            self._comment(f"green:{issue}", issue, f"fixed at {sha}\n\n{text}\n\n{self._log_link()}")

    def _step(self, name, work):
        if name in self.done:
            return
        failed = len(self.failures)
        try:
            work()
        except TicketRefused as error:
            self.loop.log(f"fleet loop: {self.repo}: full-suite bug refused: {error}")
        except (GitHubError, TrackingError, TicketFailed) as error:
            self.failures.append(str(error))
            return
        if len(self.failures) == failed:
            mark_filed(self.database, self.run["id"], name)

    def _comment(self, step, issue, body):
        marker = f"<!-- fleet-runner:{self.run['id']}:{step} -->"
        rejected = []

        def post():
            stages = {bug["stage"] for bug in bug_tickets(self.database) if bug["issue"] == issue}
            if stages - {"complete"}:
                raise GitHubError(f"the Bug {issue or 'for this file'} is still being filed")
            receipt = self._confirm(issue, marker) if stages else None
            if receipt is None:
                rejected.append(issue)
            elif not receipt["posted"]:
                self.github.comment(self.repo, issue, f"{body}\n\n{marker}")

        self._step(step, post)
        return not rejected

    def _confirm(self, issue, marker=None):
        receipt = issue_receipt(self.github, self.repo, issue, marker)
        if receipt["open"] and LABEL in receipt["labels"]:
            return receipt
        forget_bug(self.database, issue)

    def _known(self):
        return {bug["key"]: bug for bug in bug_tickets(self.database)}

    def _open_tickets(self, paths):
        found = {}
        for bug in bug_tickets(self.database):
            if bug["path"] in paths:
                found.setdefault(bug["issue"], set()).add(bug["path"])
        return {issue: sorted(names) for issue, names in found.items()}

    def _recover(self, entries):
        known = self._known()
        intents = {key: known[key] for key in map(_key, entries) if key in known and known[key]["issue"] is None}
        if not intents:
            return
        for row in open_issues(self.github, self.repo):
            body = row.get("body") or ""
            origin = ORIGIN.search(body)
            if not row["viewerDidAuthor"] or not origin:
                continue
            mine = [(key, bug["path"]) for key, bug in intents.items()
                    if (bug["origin"], bug["identity"]) == origin.groups()]
            if mine:
                stage = "labelled" if _labelled(row) else "created"
                save_bug(self.database, row["number"], mine, stage=stage, origin=origin[1], identity=origin[2])

    def _owned(self, issue, origin, identity, stage):
        receipt = issue_receipt(self.github, self.repo, issue)
        marked = ORIGIN.search(receipt["body"])
        return (receipt["open"] and receipt["authored"] and marked is not None
                and marked.groups() == (origin, identity)
                and (stage == "created" or LABEL in receipt["labels"]))

    def _file_group(self, entries):
        parse(self._text(entries, "0" * 12))
        entries = self._in_revision(entries)
        if not entries:
            return
        self._recover(entries)
        known = self._known()
        for issue in {bug["issue"] for bug in map(known.get, map(_key, entries)) if bug and bug["stage"] == "complete"}:
            self._confirm(issue)
        known = self._known()
        fresh, existing, unfinished = [], {}, {}
        for entry in entries:
            bug = known.get(_key(entry))
            if bug is None or bug["issue"] is None:
                fresh.append(entry)
            elif bug["stage"] != "complete":
                operation = (bug["issue"], bug["origin"], bug["identity"], bug["stage"])
                unfinished.setdefault(operation, []).append(entry)
            elif bug["origin"] != self.run["id"]:
                existing.setdefault(bug["issue"], []).append(entry)
        for (issue, origin, identity, stage), rows in unfinished.items():
            if not self._owned(issue, origin, identity, stage):
                forget_bug(self.database, issue)
                fresh += rows
                continue
            labels = [LABEL] if stage == "created" else []
            self._create(rows, resume=issue, origin=origin, identity=identity, labels=labels)
            if origin != self.run["id"]:
                existing.setdefault(issue, []).extend(rows)
        for issue, rows in existing.items():
            shown = _shortened(rows, size=lambda row: len(row["path"]))
            outcomes = _outcomes(shown) + self._rest(len(rows) - len(shown))
            body = (f"Newly red again at {self.run['sha']}.\n\n{outcomes}\n\n"
                    f"{self._summary(rows[0]['error'])}\n\n{self._log_link()}")
            if not self._comment(f"again:{issue}:{_key(rows[0])}", issue, body):
                fresh += rows
        if fresh:
            self._create(fresh, origin=self.run["id"], identity=self._intended(fresh), labels=[LABEL])

    def _intended(self, entries):
        known = self._known()
        return next((bug["identity"] for bug in map(known.get, map(_key, entries))
                     if bug and bug["issue"] is None and bug["origin"] == self.run["id"]), uuid4().hex[:12])

    def _in_revision(self, entries):
        root, sha = self.project.root, self.run["sha"]
        commit = ("cat-file", "-e", f"{sha}^{{commit}}")
        if git(root, *commit)[0]:
            git(root, "fetch", "--quiet", "origin")
            if git(root, *commit)[0]:
                raise TrackingError(f"the project checkout does not have {sha[:7]} yet")
        found = []
        for entry in entries:
            if self._tracked(entry["path"]):
                found.append(entry)
            else:
                self._step(f"path:{_digest(entry['path'])}", _refuse_path)
        return found

    def _create(self, entries, *, origin, identity, labels, resume=None):
        keys = [(_key(entry), entry["path"]) for entry in entries]
        if resume is None:
            save_bug(self.database, None, keys, stage="intent", origin=origin, identity=identity)
        try:
            issue = create_ticket(
                self.github, self._text(entries, identity), self._board, self._milestones,
                resume=resume, issue_type="Bug", labels=labels, keep_status=True)
        except TicketRefused:
            forget_intent(self.database, keys)
            raise
        except TicketFailed as failure:
            if failure.issue:
                stage = "labelled" if "label" in failure.done or not labels else "created"
                save_bug(self.database, failure.issue["number"], keys, stage=stage, origin=origin, identity=identity)
            raise
        save_bug(self.database, issue["number"], keys, stage="complete", origin=origin, identity=identity)

    def _board(self):
        board = self.loop.tracking.project_board(self.repo)
        if board is None:
            raise TrackingError(f"tracking has no project board for {self.repo}")
        return self.repo, board

    def _milestones(self, repo):
        return self.loop.tracking.milestones(repo).values()

    def _rest(self, hidden):
        command = f"fleet runner errors --run {self.run['id']} --repo {self.repo}"
        return f"\n\nAnd {hidden} more files. `{command}` lists every red file of this run." if hidden else ""

    def _log_link(self):
        return f"Run log: `fleet runner log --run {self.run['id']} --repo {self.repo}`"

    def _summary(self, error):
        types = dict.fromkeys(word for word in re.findall(r"\w+", error) if word in ERROR_TYPES)
        module = self._pointed_module(error)
        return "\n".join((
            f"- Error types: {', '.join(types) or 'none recognized'}",
            f"- Points at: {f'`{module}`' if module else 'no repository module'}",
            f"- Error fingerprint: {_digest(error)}",
        ))

    def _pointed_module(self, error, red=()):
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
            match = next((name for name in candidates if self._tracked(name)), None)
            if match and match not in red:
                found = match
        return found

    def _tracked(self, name):
        return (len(name) < PATH_LIMIT and _safe(name)
                and git(self.project.root, "cat-file", "-t", f"{self.run['sha']}:{name}") == (0, "blob"))

    def _text(self, entries, identity):
        suite = self.config["full_suite"]
        paths = [entry["path"] for entry in entries]
        shown = entries[:len(_shortened(paths))]
        hidden = len(paths) - len(shown)
        more = f" and {hidden} more files of this run" if hidden else ""
        names = ", ".join(f"`{entry['path']}`" for entry in shown) + more
        verb = "is" if len(paths) == 1 else "are"
        flaky = " (flaky)" if all(entry["status"] == "flaky" for entry in entries) else ""
        module = self._pointed_module(entries[0]["error"], paths)
        merges = list(dict.fromkeys(sha for entry in entries for sha in entry["merges"] or ()))
        spans = dict.fromkeys((entry["last_green_sha"] or "unknown", entry["first_red_sha"]) for entry in entries)
        keys = "\n".join(f"Runner key: {_key(entry)} `{entry['path']}`" for entry in shown)
        owned = [entry["path"] for entry in shown] + ([module] if module else [])
        return "\n".join((
            f"# runner-red / {PurePosixPath(paths[0]).name[:TITLE_NAME]}{flaky}",
            "",
            f"Outcome: {names} {verb} no longer red in the full suite.",
            f"Stop when: {names} {verb} green on a later full-suite run.",
            f"Owned paths: {', '.join(map(_shown, owned))}{more}",
            f"Branch: `task/runner-red/{_key(entries[0])}-{identity}`",
            "Checks: the project's task CI on the pushed SHA.",
            f"Milestone: {_single(suite, 'milestone', '')}",
            f"Parent: {_single(suite, 'parent', 'none')}",
            "Blocked by: none",
            "Skills: diagnose, tdd, done-check, pr",
            "Tier: normal",
            "Kind: backend",
            "Gate: none",
            "",
            *(f"Suspect merges: after last green {green} through first red {red}." for green, red in list(spans)[:20]),
            *([f"- {sha}" for sha in merges[:SHOWN_MERGES]] or ["- unknown"]),
            *([f"- and {len(merges) - SHOWN_MERGES} earlier or later merges"] if len(merges) > SHOWN_MERGES else []),
            "",
            _outcomes(shown) + self._rest(hidden),
            "",
            "First error, summarized. The run log has the full text.",
            self._summary(entries[0]["error"]),
            "",
            self._log_link(),
            "",
            keys,
            f"<!-- fleet-runner:{self.run['id']}:create:{identity} -->",
        ))


def _outcomes(entries):
    return "\n".join(
        f"- `{entry['path']}`: {'flaky, ' if entry['status'] == 'flaky' else ''}"
        f"first run: fail, rerun: {entry['rerun']['status']}" for entry in entries)


def _single(suite, name, default):
    value = suite.get(name, default)
    if value and value.splitlines() != [value]:
        raise TicketRefused(f"'full_suite.{name}' must be one line")
    return value


def _shortened(items, budget=SHOWN_CHARACTERS, size=len):
    used = 0
    for count, item in enumerate(items):
        used += size(item)
        if count and (count == SHOWN_ITEMS or used > budget):
            return items[:count]
    return items


def _safe(path):
    return (path == path.strip() and path.isprintable() and not UNSAFE & set(path)
            and not {"", ".", ".."} & set(path.split("/")))


def _shown(path):
    return path if PLAIN_PATH.fullmatch(path) else f"`{path}`"


def _refuse_path():
    raise TicketRefused("a result path is not a normalized path of a file at the tested commit")


def _digest(text):
    return sha256(text.encode(errors="replace")).hexdigest()[:16]


def _key(entry):
    return _digest(f"{entry['path']}\0{entry['error']}")
