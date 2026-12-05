"""Conditional reads of repository lists, with a validator for each page."""

from urllib.parse import quote, urlencode

from .quota import PollUnavailable


class RepositoryReads:
    def __init__(self, project, transport, quota):
        self._root = "/repos/" + "/".join(quote(part, safe="") for part in project["repository"].split("/"))
        self._transport = transport
        self._quota = quota
        self._pages = {}
        self._release_workflow = project.get("release_workflow")
        self._release_branches = tuple(dict.fromkeys(
            project[key] for key in ("staging_branch", "production_branch") if project.get(key)
        ))

    def _page(self, path):
        tag, cached = self._pages.get(path, (None, None))
        reply = self._quota.request("rest", lambda: self._transport.rest(path, tag))
        if reply.status == 304 and tag:
            return cached
        if reply.status != 200:
            raise PollUnavailable(f"GitHub REST returned HTTP {reply.status} for {path}")
        self._pages[path] = reply.headers.get("etag"), reply.data
        return reply.data

    def _rows(self, endpoint, *, key=None, latest=False, **parameters):
        page, rows = 1, []
        while True:
            path = f"{self._root}/{endpoint}?{urlencode(dict(per_page=100, page=page, **parameters))}"
            data = self._page(path)
            batch = data.get(key) if key is not None and isinstance(data, dict) else data
            if not isinstance(batch, list) or any(not isinstance(row, dict) for row in batch):
                raise PollUnavailable(f"GitHub REST returned an invalid list for {endpoint}")
            rows.extend(batch)
            if latest or len(batch) < 100:
                return rows
            page += 1

    def issues(self):
        recent = self._rows("issues", latest=True, state="all", sort="updated", direction="desc")
        opened = self._rows("issues", state="open", sort="created", direction="asc")
        return {row["number"]: row for row in opened + recent if "pull_request" not in row}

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
        return {row["number"]: row for row in self._rows("milestones", state="all")}
