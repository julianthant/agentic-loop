import re
from hashlib import sha256
from pathlib import PurePosixPath

from fleet.github.client import GitHub, GitHubError
from fleet.github.tickets import TicketFailed, TicketRefused, create_ticket
from fleet.loop.run.inputs import TrackingError
from fleet.store.runs import (
    adopt_bug, bug_tickets, filed_steps, finish_filing, mark_filed, save_bug, set_bug_open, unfiled_runs,
)

LABEL = "auto-filed"
ERROR_LIMIT = 4000
KEY = re.compile(r"^Runner key: ([0-9a-f]{16}) (.+?)\s*$", re.MULTILINE)
HOME = re.compile(r"(?:[A-Za-z]:)?(?:[/\\](?:home|Users)[/\\][^/\\\s:'\"]+|/root)(?=[/\\\s:'\"]|$)")
EMAIL = re.compile(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}")
ADDRESS = re.compile(r"0x[0-9a-fA-F]+")
TOKEN = re.compile(r"\w[\w./\\-]*")


def file_bugs(loop, project, config):
    database = project.database
    runs = unfiled_runs(database)
    if not runs and not bug_tickets(database):
        return
    _sync(database, loop.tracking.issues(project.repository))
    failures = []
    for run in runs:
        filing = _Filing(loop, project, config, run)
        filing.file()
        if filing.failures:
            failures += filing.failures
        else:
            finish_filing(database, run["id"])
    if failures:
        raise GitHubError("; ".join(failures))


def _sync(database, rows):
    for row in rows:
        if LABEL not in {label["name"] for label in row.get("labels") or []}:
            continue
        is_open = row.get("state") == "open"
        set_bug_open(database, row["number"], is_open)
        if is_open:
            for key, path in KEY.findall(row.get("body") or ""):
                adopt_bug(database, key, path, row["number"])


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
            if entry["status"] in ("confirmed", "flaky"):
                entry = entry | {"path": _line(entry["path"]), "error": _clean(entry["error"])}
                groups.setdefault(entry["error"] or entry["path"], []).append(entry)
        for cause, entries in groups.items():
            self._step(f"new:{_digest(cause)}", lambda entries=entries: self._file_group(entries))
        sha = self.run["sha"]
        still = {_line(row["path"]): _clean(row["error"]) for row in comparison["still_red"]}
        for issue, paths in self._open_tickets(still).items():
            text = "\n\n".join(f"`{path}`\n{_quote(still[path])}" for path in paths)
            self._comment(f"red:{issue}", issue, f"Still red at {sha}.\n\n{text}")
        for issue, paths in self._open_tickets({_line(path) for path in comparison["newly_green"]}).items():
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
        self._step(step, lambda: self.github.comment(self.repo, issue, body))

    def _open_tickets(self, paths):
        found = {}
        for bug in bug_tickets(self.database):
            if bug["open"] and bug["path"] in paths:
                found.setdefault(bug["issue"], set()).add(bug["path"])
        return {issue: sorted(names) for issue, names in sorted(found.items())}

    def _file_group(self, entries):
        known = {bug["key"]: bug for bug in bug_tickets(self.database) if bug["open"]}
        fresh, existing, unfinished = [], {}, {}
        for entry in entries:
            bug = known.get(_key(entry))
            if bug is None:
                fresh.append(entry)
            else:
                (existing if bug["complete"] else unfinished).setdefault(bug["issue"], []).append(entry)
        for issue, rows in unfinished.items():
            self._create(rows, resume=issue)
        for issue, rows in existing.items():
            body = f"Newly red again at {self.run['sha']}.\n\n{_outcomes(rows)}\n\n{self._log_link()}"
            self._comment(f"again:{issue}:{_key(rows[0])}", issue, body)
        if fresh:
            self._create(fresh)

    def _create(self, entries, resume=None):
        keys = [(_key(entry), entry["path"]) for entry in entries]
        try:
            issue = create_ticket(
                self.github, self._text(entries), self._board, self._milestones,
                resume=resume, issue_type="Bug", labels=[LABEL])
        except TicketFailed as failure:
            if failure.issue:
                save_bug(self.database, failure.issue["number"], keys, complete=False)
            raise
        save_bug(self.database, issue["number"], keys, complete=True)

    def _board(self):
        board = self.loop.tracking.project_board(self.repo)
        if board is None:
            raise TrackingError(f"tracking has no project board for {self.repo}")
        return self.repo, board

    def _milestones(self, repo):
        return self.loop.tracking.milestones(repo).values()

    def _log_link(self):
        return f"Run log: `fleet runner log --sha {self.run['sha']} --repo {self.repo}`"

    def _text(self, entries):
        suite = self.config["full_suite"]
        paths = [entry["path"] for entry in entries]
        names = ", ".join(f"`{path}`" for path in paths)
        verb = "is" if len(paths) == 1 else "are"
        flaky = " (flaky)" if all(entry["status"] == "flaky" for entry in entries) else ""
        module = _pointed_module(self.project.root, entries[0]["error"], paths)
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
            "First error:",
            _quote(entries[0]["error"]),
            "",
            self._log_link(),
            "",
            keys,
        ))


def _outcomes(entries):
    return "\n".join(
        f"- `{entry['path']}`: {'flaky, ' if entry['status'] == 'flaky' else ''}"
        f"first run: fail, rerun: {entry['rerun']['status']}" for entry in entries)


def _line(text):
    return " ".join(str(text).split())


def _clean(error):
    return ADDRESS.sub("0x?", EMAIL.sub("<email>", HOME.sub("<home>", error))).strip()


def _quote(error):
    lines = ["```", *error[:ERROR_LIMIT].replace("```", "'''").splitlines(), "```"]
    return "\n".join(f"> {line}" for line in lines)


def _digest(text):
    return sha256(text.encode(errors="replace")).hexdigest()[:16]


def _key(entry):
    return _digest(f"{entry['path']}\0{entry['error']}")


def _pointed_module(root, error, red):
    found = None
    for token in TOKEN.findall(error):
        parts = token.replace("\\", "/").rstrip("./").split("/")
        if ".." in parts:
            continue
        if len(parts) > 1:
            candidates = ["/".join(parts[start:]) for start in range(len(parts) - 1)]
        else:
            dotted = parts[0].split(".")
            candidates = [parts[0], *("/".join(dotted[:end]) + ".py" for end in range(len(dotted), 1, -1))]
        match = next((name for name in candidates if len(name) < 200 and (root / name).is_file()), None)
        if match and match not in red:
            found = match
    return found
