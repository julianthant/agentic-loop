import builtins
import re
from hashlib import sha256
from pathlib import PurePosixPath
from urllib.parse import urlencode

from fleet.github.checkout import git
from fleet.github.client import GitHub, GitHubError
from fleet.github.tickets import TicketFailed, TicketRefused, create_ticket, open_labelled, parse
from fleet.loop.run.inputs import TrackingError
from fleet.store.runs import (
    adopt_bug, bug_tickets, filed_steps, finish_filing, forget_bug, mark_filed, save_bug, unfiled_runs,
)

LABEL = "auto-filed"
TRACKING_PAGE = "http://127.0.0.1:8790"
KEY = re.compile(r"^Runner key: ([0-9a-f]{16}) (.+?)\s*$", re.MULTILINE)
ORIGIN = re.compile(r"<!-- fleet-runner:([0-9a-f]{32}):create -->")
SAFE_PATH = re.compile(r"[\w+.-]+(?:/[\w+.-]+)*")
TOKEN = re.compile(r"\w[\w./\\-]*")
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
    for issue, complete in {(bug["issue"], bug["complete"]) for bug in bug_tickets(database)}:
        row = rows.get(issue)
        if row is None:
            try:
                row = loop.tracking.fresh_issue(repo, issue)
            except TrackingError:
                continue
        if row.get("state") != "open" or complete and not _labelled(row):
            forget_bug(database, issue)
    for row in rows.values():
        if row.get("state") == "open" and _labelled(row):
            _adopt(database, row)


def _labelled(row):
    return LABEL in {label["name"] for label in row.get("labels") or []}


def _adopt(database, row):
    body = row.get("body") or ""
    origin = ORIGIN.search(body)
    for key, path in KEY.findall(body):
        if _safe(path):
            adopt_bug(database, key, path, row["number"], origin[1] if origin else "")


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
                groups.setdefault(entry["error"] or entry["path"], []).append(entry)
            else:
                self._step(f"path:{_digest(entry['path'])}", _refuse_path)
        for cause, entries in groups.items():
            self._step(f"new:{_digest(cause)}", lambda entries=entries: self._file_group(entries))
        sha = self.run["sha"]
        still = {row["path"]: row["error"] for row in comparison["still_red"]}
        for issue, paths in self._open_tickets(still).items():
            text = "\n\n".join(f"`{path}`\n{self._summary(still[path])}" for path in paths)
            self._comment(f"red:{issue}", issue, f"Still red at {sha}.\n\n{text}\n\n{self._log_link()}")
        for issue, paths in self._open_tickets(set(comparison["newly_green"])).items():
            self._comment(f"green:{issue}", issue, f"fixed at {sha}\n\n" + "\n".join(f"- `{path}`" for path in paths))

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

        def post():
            posted = self.loop.tracking.fresh_issue(self.repo, issue).get("comments") or []
            if not any(marker in (comment.get("body") or "") for comment in posted):
                self.github.comment(self.repo, issue, f"{body}\n\n{marker}")

        self._step(step, post)

    def _open_tickets(self, paths):
        found = {}
        for bug in bug_tickets(self.database):
            if bug["path"] in paths:
                found.setdefault(bug["issue"], set()).add(bug["path"])
        return {issue: sorted(names) for issue, names in sorted(found.items())}

    def _file_group(self, entries):
        known = {bug["key"]: bug for bug in bug_tickets(self.database)}
        if any(_key(entry) not in known for entry in entries):
            parse(self._text(entries))
            for row in open_labelled(self.github, self.repo, LABEL):
                _adopt(self.database, row)
            known = {bug["key"]: bug for bug in bug_tickets(self.database)}
        fresh, existing, unfinished = [], {}, {}
        for entry in entries:
            bug = known.get(_key(entry))
            if bug is None:
                fresh.append(entry)
                continue
            if not bug["complete"]:
                unfinished.setdefault((bug["issue"], bug["origin"]), []).append(entry)
            if bug["origin"] != self.run["id"] or bug["complete"]:
                existing.setdefault(bug["issue"], []).append(entry)
        for (issue, origin), rows in unfinished.items():
            self._create(rows, resume=issue, origin=origin)
        for issue, rows in existing.items():
            body = (f"Newly red again at {self.run['sha']}.\n\n{_outcomes(rows)}\n\n"
                    f"{self._summary(rows[0]['error'])}\n\n{self._log_link()}")
            self._comment(f"again:{issue}:{_key(rows[0])}", issue, body)
        if fresh:
            self._create(fresh, origin=self.run["id"])

    def _create(self, entries, *, origin, resume=None):
        keys = [(_key(entry), entry["path"]) for entry in entries]
        try:
            issue = create_ticket(
                self.github, self._text(entries), self._board, self._milestones,
                resume=resume, issue_type="Bug", labels=[LABEL], keep_status=True)
        except TicketFailed as failure:
            if failure.issue:
                save_bug(self.database, failure.issue["number"], keys, complete=False, origin=origin)
            raise
        save_bug(self.database, issue["number"], keys, complete=True, origin=origin)

    def _board(self):
        board = self.loop.tracking.project_board(self.repo)
        if board is None:
            raise TrackingError(f"tracking has no project board for {self.repo}")
        return self.repo, board

    def _milestones(self, repo):
        return self.loop.tracking.milestones(repo).values()

    def _log_link(self):
        query = urlencode({"repo": self.repo, "sha": self.run["sha"], "log": 1})
        return f"[Run log for {self.run['sha'][:7]}]({TRACKING_PAGE}/api/runner?{query}) on the Fleet machine."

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
        for token in TOKEN.findall(error):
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
        root = self.project.root
        return (len(name) < 200 and _safe(name) and (root / name).is_file()
                and git(root, "ls-files", "--error-unmatch", "--", name)[0] == 0)

    def _text(self, entries):
        suite = self.config["full_suite"]
        paths = [entry["path"] for entry in entries]
        names = ", ".join(f"`{path}`" for path in paths)
        verb = "is" if len(paths) == 1 else "are"
        flaky = " (flaky)" if all(entry["status"] == "flaky" for entry in entries) else ""
        module = self._pointed_module(entries[0]["error"], paths)
        merges = dict.fromkeys(sha for entry in entries for sha in entry["merges"] or ())
        spans = dict.fromkeys((entry["last_green_sha"] or "unknown", entry["first_red_sha"]) for entry in entries)
        keys = "\n".join(f"Runner key: {_key(entry)} {entry['path']}" for entry in entries)
        return "\n".join((
            f"# runner-red / {PurePosixPath(paths[0]).name}{flaky}",
            "",
            f"Outcome: {names} {verb} no longer red in the full suite.",
            f"Stop when: {names} {verb} green on a later full-suite run.",
            f"Owned paths: {', '.join(paths + ([module] if module else []))}",
            f"Branch: `task/runner-red/{_key(entries[0])}-{self.run['sha'][:7]}`",
            "Checks: the project's task CI on the pushed SHA.",
            f"Milestone: {_line(suite.get('milestone', ''))}",
            f"Parent: {_line(suite.get('parent', 'none'))}",
            "Blocked by: none",
            "Skills: diagnose, tdd, done-check, pr",
            "Tier: normal",
            "Kind: backend",
            "Gate: none",
            "",
            *(f"Suspect merges: after last green {green} through first red {red}." for green, red in spans),
            *([f"- {sha}" for sha in merges] or ["- unknown"]),
            "",
            _outcomes(entries),
            "",
            "First error, summarized. The run log has the full text.",
            self._summary(entries[0]["error"]),
            "",
            self._log_link(),
            "",
            keys,
            f"<!-- fleet-runner:{self.run['id']}:create -->",
        ))


def _outcomes(entries):
    return "\n".join(
        f"- `{entry['path']}`: {'flaky, ' if entry['status'] == 'flaky' else ''}"
        f"first run: fail, rerun: {entry['rerun']['status']}" for entry in entries)


def _line(text):
    return " ".join(text.split())


def _safe(path):
    return SAFE_PATH.fullmatch(path) is not None and not {".", ".."} & set(path.split("/"))


def _refuse_path():
    raise TicketRefused("a result path is not a normalized repository-relative path")


def _digest(text):
    return sha256(text.encode(errors="replace")).hexdigest()[:16]


def _key(entry):
    return _digest(f"{entry['path']}\0{entry['error']}")
