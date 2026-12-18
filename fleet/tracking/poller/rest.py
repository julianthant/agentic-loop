import base64
import binascii
import re
from collections import OrderedDict
from threading import Lock
from urllib.parse import quote, urlencode

from fleet.tracking.release import matching_pulls, release_heads

from .deadline import UNBOUNDED, DeadlineReached
from .delta import Feed, discussions
from .quota import BudgetReached, PollUnavailable
from .unlisted import Unlisted, referenced


def reusable_runs(sample, sha, recent, now, interval):
    if recent.last_good_at is not None and recent.last_good_at > sample.last_good_at:
        fields = ("run_attempt", "status", "conclusion")
        for key, row in recent.data.items():
            cached = sample.data.get(key)
            if row.get("head_sha") == sha and (not cached or any(row.get(field) != cached.get(field) for field in fields)):
                return False
    if 0 <= now - sample.last_good_at < interval:
        return True
    return bool(sample.data) and all(row.get("status") == "completed" and row.get("conclusion")
                                     for row in sample.data.values())


class RestError(PollUnavailable):
    def __init__(self, status, path):
        super().__init__(f"GitHub REST returned HTTP {status} for {path}")
        self.status = status


class RepositoryReads:
    def __init__(self, project, transport, quota, *, links=dict, found=None):
        self._root = "/repos/" + "/".join(quote(part, safe="") for part in project["repository"].split("/"))
        self._repository = project["repository"]
        self._transport = transport
        self._quota = quota
        self._pages = {}
        self._demand_pages = OrderedDict()
        self._pages_lock = Lock()
        self._tickets = {}
        self._comments = Feed()
        self._issues = Feed()
        self._recover_issues = False
        self._links = links
        self._found = found
        self.unlisted = Unlisted()
        self._release_heads = {}
        workflows = project.get("release_workflow") or []
        self._release_workflows = [workflows] if isinstance(workflows, str) else workflows
        self._release_branches = tuple(dict.fromkeys(
            project[key] for key in ("staging_branch", "production_branch") if project.get(key)
        ))

    def _page(self, path, *, source, demand=False, allow_missing=False, deadline=UNBOUNDED, issue=None):
        pages = self._demand_pages if demand else self._pages
        with self._pages_lock:
            entry = pages.get(path)
            if demand and entry is not None:
                pages.move_to_end(path)
        tag, cached = entry if entry is not None else (None, None)
        reply = self._quota.request("rest", source, lambda: self._transport.rest(path, tag, deadline), issue=issue)
        if reply.status == 304 and tag:
            return cached
        missing = allow_missing and reply.status == 404
        if reply.status != 200 and not missing:
            raise RestError(reply.status, path)
        data = None if missing else reply.data
        with self._pages_lock:
            if pages.get(path) is not entry:
                return data
            if missing:
                pages.pop(path, None)
            else:
                pages[path] = reply.headers.get("etag"), data
                if demand and len(pages) > 128:
                    pages.popitem(last=False)
        return data

    def _rows(self, endpoint, *, source=None, key=None, latest=False, max_pages=None, per_page=100, demand=False,
              deadline=UNBOUNDED, **parameters):
        page, rows = 1, []
        while True:
            path = f"{self._root}/{endpoint}?{urlencode(dict(per_page=per_page, page=page, **parameters))}"
            data = self._page(path, source=source or endpoint, demand=demand or max_pages is not None,
                              deadline=deadline)
            batch = data.get(key) if key is not None and isinstance(data, dict) else data
            if not isinstance(batch, list) or any(not isinstance(row, dict) for row in batch):
                raise PollUnavailable(f"GitHub REST returned an invalid list for {endpoint}")
            rows.extend(batch)
            if latest or len(batch) < per_page or page == max_pages:
                return rows
            page += 1

    def issues(self, start):
        try:
            data = self._issues.refresh(
                start, self._full_issues,
                lambda since: self._rows("issues", state="all", since=since, demand=True),
                lambda before, rows: before | {row["number"]: row for row in rows if "pull_request" not in row},
                recovering=self._recover_issues,
            )
            data = self._issues.add(self.unlisted.rows(
                data, referenced(data, self._links(), self._repository),
                lambda number: self.issue(number, caller="unlisted"), start))
        except BudgetReached:
            self._recover_issues = True
            raise
        self._recover_issues = False
        return data

    def _full_issues(self):
        recent = self._rows("issues", latest=True, state="all", sort="updated", direction="desc")
        opened = self._rows("issues", state="open", sort="created", direction="asc")
        return {row["number"]: row for row in opened + recent if "pull_request" not in row}

    def issue_history(self):
        return self._rows("issues", source="issue_history", state="all", sort="created", direction="asc")

    def issue(self, number, *, caller="lookup"):
        row = self._page(f"{self._root}/issues/{number}", source="issue_on_demand", demand=True,
                         allow_missing=True, issue=(caller, f"{self._repository}#{number}"))
        if row is None:
            return None
        if not isinstance(row, dict) or row.get("number") != number or not row.get("node_id"):
            raise PollUnavailable("GitHub REST returned an invalid issue")
        if "pull_request" in row:
            return None
        if self._found is not None:
            self._found(row)
        return row

    def repository_comments(self, start):
        def merge(before, rows):
            return discussions(before, rows, self._repository)

        return self._comments.refresh(
            start, lambda: merge({}, self._rows("issues/comments", source="comments")),
            lambda since: self._rows("issues/comments", source="comments", demand=True, since=since),
            merge,
        )

    def comments(self, number):
        return self._rows(f"issues/{number}/comments", source="comments", max_pages=10)

    def issue_links(self, row):
        number = row["number"]
        return {
            "sub_issues": self._issue_links(number, "sub_issues", row.get("sub_issues_summary"), "total"),
            "blocked_by": self.blockers(row),
        }

    def blockers(self, row):
        return self._issue_links(row["number"], "dependencies/blocked_by",
                                 row.get("issue_dependencies_summary"), "total_blocked_by")

    def _issue_links(self, number, endpoint, summary, count):
        if isinstance(summary, dict) and type(summary.get(count)) is int and summary[count] == 0:
            return []
        rows = self._rows(f"issues/{number}/{endpoint}", source="issue_details", demand=True)
        links = []
        for row in rows:
            repo = re.fullmatch(r"https://api\.github\.com/repos/([\w.-]+/[\w.-]+)",
                                str(row.get("repository_url", "")), re.ASCII)
            if (repo is None
                    or type(row.get("number")) is not int or row.get("state") not in ("open", "closed")):
                raise PollUnavailable(f"GitHub REST returned an invalid issue link for {endpoint}")
            links.append({"number": row["number"], "state": row["state"].upper(),
                          "repository": {"nameWithOwner": repo[1]}})
        return links

    def pulls(self):
        self._release_heads = {}
        opened = self._rows("pulls", state="open", sort="created", direction="asc")
        recent = self._rows("pulls", latest=True, state="all", sort="updated", direction="desc")
        pulls = {row["number"]: row for row in opened + recent}
        if len(self._release_workflows) > 1:
            self._release_heads = release_heads(pulls, self._release_branches)
        return pulls

    def heads(self):
        return {row["name"]: row["commit"]["sha"] for row in self._rows("branches", source="heads")}

    def runs(self):
        rows = self._rows("actions/runs", source="runs", key="workflow_runs", latest=True)
        shas = sorted({sha for _, sha in self._release_heads.values()})
        for workflow in self._release_workflows:
            endpoint = f"actions/workflows/{quote(workflow, safe='')}/runs"
            for branch in self._release_branches:
                rows.extend(self._rows(endpoint, source="runs", key="workflow_runs", latest=True, branch=branch))
            for sha in shas:
                runs = self._rows(endpoint, source="runs", key="workflow_runs", latest=True, demand=True,
                                  event="pull_request", head_sha=sha)
                rows.extend(run for run in runs if any(matching_pulls(run, self._release_heads)))
        return {row["id"]: row for row in rows}

    def jobs(self, run_id, deadline=UNBOUNDED):
        return self.attempt_jobs(run_id, deadline)["jobs"]

    def attempt_jobs(self, run_id, deadline=UNBOUNDED):
        run = self._page(f"{self._root}/actions/runs/{run_id}", source="jobs", demand=True, deadline=deadline)
        attempt = run.get("run_attempt") if isinstance(run, dict) else None
        if type(attempt) is not int or attempt < 1 or run.get("id") != run_id:
            raise PollUnavailable("GitHub REST returned an invalid workflow run")
        endpoint = f"actions/runs/{run_id}/attempts/{attempt}/jobs"
        try:
            return {"attempt": attempt, "jobs": self._rows(
                endpoint, source="jobs", key="jobs", demand=True, deadline=deadline
            )}
        except RestError as error:
            if not 500 <= error.status < 600:
                raise
        try:
            rows = self._rows(endpoint, source="jobs", key="jobs", per_page=30, demand=True, deadline=deadline)
        except PollUnavailable as error:
            if isinstance(error, (DeadlineReached, BudgetReached)):
                raise
            rows = self._check_jobs(run_id, run.get("head_sha"), deadline)
        return {"attempt": attempt, "jobs": rows}

    def _check_jobs(self, run_id, sha, deadline):
        if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha):
            raise PollUnavailable("GitHub REST returned an invalid workflow head SHA")
        checks = self._rows(f"commits/{sha}/check-runs", source="jobs", key="check_runs", filter="latest", demand=True,
                            deadline=deadline)
        job_url = re.compile(rf"https://github\.com{re.escape(self._root.removeprefix('/repos'))}"
                             rf"/actions/runs/{run_id}/job/([1-9][0-9]{{0,18}})", re.IGNORECASE)
        jobs = []
        for check in checks:
            url = check.get("details_url")
            match = job_url.fullmatch(url) if isinstance(url, str) else None
            if match:
                jobs.append({key: check.get(key) for key in
                             ("name", "status", "conclusion", "started_at", "completed_at")} | {
                    "id": int(match[1]), "run_id": run_id, "head_sha": sha, "html_url": url, "steps": [],
                })
        return jobs

    def job_errors(self, job_id, deadline=UNBOUNDED, first=False):
        path = f"{self._root}/actions/jobs/{job_id}/logs"
        reply = self._quota.request("rest", "job_logs", lambda: self._transport.job_log(path, deadline, first))
        if reply.status != 200:
            raise RestError(reply.status, path)
        return reply.data

    def commit(self, sha, deadline=UNBOUNDED):
        row = self._page(f"{self._root}/commits/{sha}", source="commit", demand=True, allow_missing=True,
                         deadline=deadline)
        full = row.get("sha") if isinstance(row, dict) else None
        return full if isinstance(full, str) and re.fullmatch(r"[0-9a-f]{40}", full) else None

    def dispatch_workflow(self, name, deadline=UNBOUNDED):
        found = self._page(f"{self._root}/actions/workflows/{quote(name, safe='')}", source="dispatch_workflow",
                           demand=True, allow_missing=True, deadline=deadline)
        found = found if isinstance(found, dict) else {}
        repository = self._page(self._root, source="dispatch_workflow", demand=True, deadline=deadline)
        branch = repository.get("default_branch") if isinstance(repository, dict) else None
        if not isinstance(branch, str) or not branch:
            raise PollUnavailable("GitHub REST returned no default branch")
        path = f"{self._root}/contents/.github/workflows/{quote(name, safe='')}?{urlencode({'ref': branch})}"
        file = self._page(path, source="dispatch_workflow", demand=True, allow_missing=True, deadline=deadline)
        text = None
        if isinstance(file, dict) and file.get("encoding") == "base64" and isinstance(file.get("content"), str):
            try:
                text = base64.b64decode(file["content"]).decode()
            except (binascii.Error, UnicodeDecodeError):
                text = None
        return {"state": found.get("state"), "path": found.get("path"), "default_branch": branch, "text": text}

    def commit_runs(self, sha, deadline=UNBOUNDED):
        rows = self._rows("actions/runs", source="commit_runs", key="workflow_runs", demand=True, head_sha=sha,
                          deadline=deadline)
        return {row["id"]: row for row in rows}

    def annotations(self, job_id, progress, deadline=UNBOUNDED, wanted=20):
        failures = progress["failures"]
        while progress["page"] is not None:
            query = urlencode({"per_page": 100, "page": progress["page"]})
            batch = self._page(f"{self._root}/check-runs/{job_id}/annotations?{query}", source="annotations",
                               demand=True, deadline=deadline)
            if not isinstance(batch, list) or any(not isinstance(row, dict) for row in batch):
                raise PollUnavailable("GitHub REST returned an invalid list for annotations")
            for row in batch:
                if row.get("annotation_level") == "failure" and len(failures) < wanted and all(
                        row.get("message") != kept.get("message") for kept in failures):
                    failures.append(row)
            progress["page"] = None if len(failures) >= wanted or len(batch) < 100 else progress["page"] + 1
        return progress

    def artifacts(self, run_id, name=None, deadline=UNBOUNDED):
        return {"artifacts": self._rows(f"actions/runs/{run_id}/artifacts", source="artifacts", key="artifacts", demand=True,
                                        deadline=deadline, **({"name": name} if name else {}))}

    def artifact(self, artifact_id, deadline=UNBOUNDED):
        path = f"{self._root}/actions/artifacts/{artifact_id}/zip"
        reply = self._quota.request("rest", "artifact_downloads", lambda: self._transport.artifact(path, deadline))
        if reply.status in (404, 410):
            return None
        if reply.status != 200:
            raise RestError(reply.status, path)
        return reply.data

    def milestones(self):
        rows = {row["number"]: row for row in self._rows("milestones", state="all")}
        for row in rows.values():
            if "title" in row:
                counts = self._ticket_counts(row)
                if counts:
                    row["tickets"] = counts
        return rows

    def _ticket_counts(self, row):
        key = tuple(row.get(name) for name in ("title", "open_issues", "closed_issues", "updated_at"))
        cached = self._tickets.get(row["number"])
        if cached and cached[0] == key:
            return cached[1]
        counts = {}
        try:
            for state in ("open", "closed"):
                title = str(row["title"]).replace('"', '\\"')
                query = f'repo:{self._repository} milestone:"{title}" type:Task,Bug is:issue state:{state}'
                data = self._page(f"/search/issues?{urlencode({'q': query, 'per_page': 1})}", source="milestone_counts")
                if not isinstance(data, dict) or type(data.get("total_count")) is not int:
                    return None
                counts[state] = data["total_count"]
        except PollUnavailable:
            return None
        self._tickets[row["number"]] = key, counts
        return counts
