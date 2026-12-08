import re
from uuid import uuid4

from fleet.github.checkout import git
from fleet.github.client import GitHub, GitHubError
from fleet.github.tickets import (
    TicketFailed, TicketRefused, create_ticket, filed_issues, issue_receipt, parse, was_unlabelled,
)
from fleet.loop.run import filing_text as text
from fleet.loop.run.inputs import TrackingError
from fleet.store.runs import (
    bug_tickets, filed_steps, finish_filing, forget_bug, forget_intent, mark_filed, save_bug, unfiled_runs,
)

LABEL = "auto-filed"
GROUP_LIMIT = 10
ORIGIN = re.compile(r"<!-- fleet-runner:([0-9a-f]{32}):create:([0-9a-f]{12}) -->")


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
        groups, unsafe = {}, []
        for entry in comparison["newly_red"]:
            if entry["status"] not in ("confirmed", "flaky"):
                continue
            if text.safe(entry["path"]):
                cause = ("error", entry["error"]) if entry["error"] else ("path", entry["path"])
                groups.setdefault(cause, []).append(entry)
            else:
                unsafe.append(entry["path"])
        largest = max(map(len, groups.values()), default=0)
        if largest > GROUP_LIMIT:
            self.loop.log(f"fleet loop: {self.repo}: full-suite filing stopped for run {self.run['id']}: "
                          f"one cause has {largest} files, over the limit of {GROUP_LIMIT}")
            return
        for path in unsafe:
            self._step(f"path:{text.digest(path)}", text.refuse_path)
        for cause, entries in groups.items():
            self._step(f"new:{text.digest(chr(0).join(cause))}", lambda entries=entries: self._file_group(entries))
        sha = self.run["sha"]
        still = {row["path"]: row["error"] for row in comparison["still_red"]}
        for issue, paths in self._open_tickets(still).items():
            causes = {}
            for path in paths:
                causes.setdefault(still[path], []).append(path)
            lines = [line for error, names in causes.items()
                     for line in ("", self._summary(error), *(f"- `{name}`" for name in names))]
            body = "\n".join((f"Still red at {sha}.", *lines, "", self._log_link()))
            self._comment(f"red:{issue}", issue, body)
        for issue, paths in self._open_tickets(set(comparison["newly_green"])).items():
            lines = [f"- `{path}`" for path in paths]
            self._comment(f"green:{issue}", issue, "\n".join((f"fixed at {sha}", "", *lines, "", self._log_link())))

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
        intents = {key: known[key] for key in map(text.key, entries) if key in known and known[key]["issue"] is None}
        if not intents:
            return
        for row in filed_issues(self.github, self.repo):
            body = row.get("body") or ""
            origin = ORIGIN.search(body)
            if not row["viewerDidAuthor"] or not origin:
                continue
            mine = [(key, bug["path"]) for key, bug in intents.items()
                    if (bug["origin"], bug["identity"]) == origin.groups()]
            if not mine:
                continue
            if row["state"] != "OPEN":
                self._concede(row["number"], mine, origin[1])
                continue
            stage = "labelled" if _labelled(row) or was_unlabelled(self.github, self.repo, row, LABEL) else "created"
            save_bug(self.database, row["number"], mine, stage=stage, origin=origin[1], identity=origin[2])

    def _concede(self, issue, keys, origin):
        if origin == self.run["id"]:
            for key, _ in keys:
                mark_filed(self.database, origin, f"closed:{key}")
                self.done.add(f"closed:{key}")
            self.loop.log(f"fleet loop: {self.repo}: #{issue} was closed before its create reply was read; "
                          f"no second Bug is filed for run {origin}")
        forget_intent(self.database, keys)

    def _owned(self, issue, origin, identity, stage):
        receipt = issue_receipt(self.github, self.repo, issue)
        marked = ORIGIN.search(receipt["body"])
        return (receipt["open"] and receipt["authored"] and marked is not None
                and marked.groups() == (origin, identity)
                and (stage == "created" or LABEL in receipt["labels"]))

    def _file_group(self, entries):
        parse(self._render(entries, "0" * 12))
        entries = self._in_revision(entries)
        if not entries:
            return
        self._recover(entries)
        entries = [entry for entry in entries if f"closed:{text.key(entry)}" not in self.done]
        known = self._known()
        for issue in {bug["issue"] for bug in map(known.get, map(text.key, entries)) if bug and bug["stage"] == "complete"}:
            self._confirm(issue)
        known = self._known()
        fresh, existing, unfinished = [], {}, {}
        for entry in entries:
            bug = known.get(text.key(entry))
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
            body = "\n".join((f"Newly red again at {self.run['sha']}.", "", *text.outcomes(rows), "",
                              self._summary(rows[0]["error"]), "", self._log_link()))
            if not self._comment(f"again:{issue}:{text.key(rows[0])}", issue, body):
                fresh += rows
        if fresh:
            self._create(fresh, origin=self.run["id"], identity=self._intended(fresh), labels=[LABEL])

    def _intended(self, entries):
        known = self._known()
        return next((bug["identity"] for bug in map(known.get, map(text.key, entries))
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
            if text.tracked(self.project.root, sha, entry["path"]):
                found.append(entry)
            else:
                self._step(f"path:{text.digest(entry['path'])}", text.refuse_path)
        return found

    def _create(self, entries, *, origin, identity, labels, resume=None):
        keys = [(text.key(entry), entry["path"]) for entry in entries]
        if resume is None:
            save_bug(self.database, None, keys, stage="intent", origin=origin, identity=identity)
        try:
            issue = create_ticket(
                self.github, self._render(entries, identity), self._board, self._milestones,
                resume=resume, issue_type="Bug", labels=labels, keep_status=True,
                milestone_title=self.config["full_suite"].get("milestone"))
        except TicketRefused:
            forget_intent(self.database, keys)
            raise
        except TicketFailed as failure:
            if failure.issue:
                stage = "labelled" if "label" in failure.done or not labels else "created"
                save_bug(self.database, failure.issue["number"], keys, stage=stage, origin=origin, identity=identity)
            raise
        save_bug(self.database, issue["number"], keys, stage="complete", origin=origin, identity=identity)

    def _summary(self, error):
        return text.summary(self.project.root, self.run["sha"], error)

    def _log_link(self):
        return f"Run log: `fleet runner log --run {self.run['id']} --repo {self.repo}`"

    def _render(self, entries, identity):
        return text.ticket(entries, identity, root=self.project.root, run=self.run,
                           suite=self.config["full_suite"], log_link=self._log_link())

    def _board(self):
        board = self.loop.tracking.project_board(self.repo)
        if board is None:
            raise TrackingError(f"tracking has no project board for {self.repo}")
        return self.repo, board

    def _milestones(self, repo):
        return self.loop.tracking.milestones(repo).values()
