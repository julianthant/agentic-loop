"""Conditional reads of repository lists, with a validator for each page."""

from collections import OrderedDict
from urllib.parse import quote, urlencode

from .quota import PollUnavailable


class RepositoryReads:
    def __init__(self, project, transport, quota):
        self._root = "/repos/" + "/".join(quote(part, safe="") for part in project["repository"].split("/"))
        self._repository = project["repository"]
        self._transport = transport
        self._quota = quota
        self._pages = {}
        self._demand_pages = OrderedDict()
        self._tickets = {}
        self._release_workflow = project.get("release_workflow")
        self._release_branches = tuple(dict.fromkeys(
            project[key] for key in ("staging_branch", "production_branch") if project.get(key)
        ))

    def _page(self, path, *, demand=False, allow_missing=False):
        pages = self._demand_pages if demand else self._pages
        tag, cached = pages.get(path, (None, None))
        if demand and path in pages:
            pages.move_to_end(path)
        reply = self._quota.request("rest", lambda: self._transport.rest(path, tag))
        if reply.status == 304 and tag:
            return cached
        if allow_missing and reply.status == 404:
            pages.pop(path, None)
            return None
        if reply.status != 200:
            raise PollUnavailable(f"GitHub REST returned HTTP {reply.status} for {path}")
        pages[path] = reply.headers.get("etag"), reply.data
        if demand and len(pages) > 128:
            pages.popitem(last=False)
        return reply.data

    def _rows(self, endpoint, *, key=None, latest=False, max_pages=None, **parameters):
        page, rows = 1, []
        while True:
            path = f"{self._root}/{endpoint}?{urlencode(dict(per_page=100, page=page, **parameters))}"
            data = self._page(path, demand=max_pages is not None)
            batch = data.get(key) if key is not None and isinstance(data, dict) else data
            if not isinstance(batch, list) or any(not isinstance(row, dict) for row in batch):
                raise PollUnavailable(f"GitHub REST returned an invalid list for {endpoint}")
            rows.extend(batch)
            if latest or len(batch) < 100 or page == max_pages:
                return rows
            page += 1

    def issues(self):
        recent = self._rows("issues", latest=True, state="all", sort="updated", direction="desc")
        opened = self._rows("issues", state="open", sort="created", direction="asc")
        return {row["number"]: row for row in opened + recent if "pull_request" not in row}

    def issue_history(self):
        return self._rows("issues", state="all", sort="created", direction="asc")

    def issue(self, number):
        row = self._page(f"{self._root}/issues/{number}", demand=True, allow_missing=True)
        if row is None:
            return None
        if not isinstance(row, dict) or row.get("number") != number or not row.get("node_id"):
            raise PollUnavailable("GitHub REST returned an invalid issue")
        return None if "pull_request" in row else row

    def comments(self, number):
        return self._rows(f"issues/{number}/comments", max_pages=10)

    def pulls(self):
        opened = self._rows("pulls", state="open", sort="created", direction="asc")
        recent = self._rows("pulls", latest=True, state="all", sort="updated", direction="desc")
        return {row["number"]: row for row in opened + recent}

    def heads(self):
        return {row["name"]: row["commit"]["sha"] for row in self._rows("branches")}

    def runs(self):
        rows = self._rows("actions/runs", key="workflow_runs", latest=True)
        if self._release_workflow:
            endpoint = f"actions/workflows/{quote(self._release_workflow, safe='')}/runs"
            for branch in self._release_branches:
                rows.extend(self._rows(endpoint, key="workflow_runs", latest=True, branch=branch))
        return {row["id"]: row for row in rows}

    def milestones(self):
        rows = {row["number"]: row for row in self._rows("milestones", state="all")}
        for row in rows.values():
            if "title" in row:
                counts = self._ticket_counts(row)
                if counts:
                    row["tickets"] = counts
        return rows

    def _ticket_counts(self, row):
        # Task and Bug issues only, from search totals. shortcut: recounted when GitHub's own counters or
        # the milestone change, so retyping an issue alone shows up at the next such change.
        key = tuple(row.get(name) for name in ("title", "open_issues", "closed_issues", "updated_at"))
        cached = self._tickets.get(row["number"])
        if cached and cached[0] == key:
            return cached[1]
        counts = {}
        try:
            for state in ("open", "closed"):
                title = str(row["title"]).replace('"', '\\"')
                query = f'repo:{self._repository} milestone:"{title}" type:Task,Bug is:issue state:{state}'
                data = self._page(f"/search/issues?{urlencode({'q': query, 'per_page': 1})}")
                if not isinstance(data, dict) or type(data.get("total_count")) is not int:
                    return None
                counts[state] = data["total_count"]
        except PollUnavailable:
            return None  # the rest of the milestone still serves; the next read retries
        self._tickets[row["number"]] = key, counts
        return counts
