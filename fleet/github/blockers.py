from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from fleet.config.project import ConfigError, read_toml
from fleet.github.client import GitHubError
from fleet.orca.custody import host_lock
from fleet.orca.worker_environment import local_store
from fleet.store import StoreError, open_project, seats
from fleet.store.accounts import AccountsStoreError
from fleet.store.blockers import blocker_receipts, save_blocker_receipts

WRITER = "query BlockerWriter { viewer { id } }"
BEFORE = """
query BeforeBlocker($issue: ID!) {
  viewer { id }
  node(id: $issue) { ... on Issue {
    blockedBy(first: 100) { nodes { id } }
    timelineItems(last: 1, itemTypes: [BLOCKED_BY_ADDED_EVENT]) {
      nodes { ... on BlockedByAddedEvent { id } }
    }
  } }
}
"""
ADD_BLOCKED_BY = """
mutation AddBlockedBy($issue: ID!, $blocker: ID!) {
  addBlockedBy(input: {issueId: $issue, blockingIssueId: $blocker}) {
    issue {
      id
      timelineItems(last: 2, itemTypes: [BLOCKED_BY_ADDED_EVENT]) {
        nodes { ... on BlockedByAddedEvent { id actor { ... on Node { id } } blockingIssue { id } } }
      }
    }
  }
}
"""
REMOVE_BLOCKED_BY = """
mutation RemoveBlockedBy($issue: ID!, $blocker: ID!) {
  removeBlockedBy(input: {issueId: $issue, blockingIssueId: $blocker}) {
    issue { id } blockingIssue { id }
  }
}
"""
COMMENTS = """
query BlockerComments($issue: ID!, $before: String) {
  viewer { id }
  node(id: $issue) { ... on Issue {
    comments(last: 100, before: $before) {
      nodes { body author { ... on Node { id } } } pageInfo { hasPreviousPage startCursor }
    }
  } }
}
"""
RECEIPT_PREFIX = "Fleet linked a body blocker "


def receipt(event):
    return f"{RECEIPT_PREFIX}<!-- fleet-blocker:{event} -->"


def project_database(repo):
    matches = []
    for path in local_store().reservations(seats.served):
        database = Path(path)
        try:
            config = read_toml(database.parent.parent / "fleet.toml")
        except (ConfigError, OSError):
            continue
        if database.is_file() and config.get("repository", "").casefold() == repo.casefold():
            matches.append(database)
    if len(matches) != 1:
        raise GitHubError(f"Cannot identify the registered project database for {repo}")
    return matches[0]


class Receipts:
    def __init__(self, github, repo, number):
        self.github, self.repo, self.number = github, repo, number
        self.database = project_database(repo)
        with open_project(self.database) as store:
            self.state = blocker_receipts(store, number)

    def save(self, pending):
        self.state["pending"] = pending
        with open_project(self.database) as store:
            save_blocker_receipts(store, self.number, self.state)

    def record(self, issue, body, event=None, writer=None):
        if event:
            self.state["writers"][event] = writer
        self.save({"issue": issue, "body": body, "writer": writer, "event": event})
        self.github.comment(self.repo, self.number, body)
        self.save(None)

    def resume(self):
        pending = self.state.get("pending")
        if not pending:
            return
        variables = {"issue": pending["issue"], "before": None}
        while True:
            result = self.github.graphql(COMMENTS, variables)
            page = result["node"]["comments"]
            if any(node["body"] == pending["body"] and pending["writer"]
                   and (node["author"] or {}).get("id") == pending["writer"]
                   for node in page["nodes"]):
                break
            if not page["pageInfo"]["hasPreviousPage"]:
                pending["writer"] = result["viewer"]["id"]
                if pending["event"]:
                    self.state["writers"][pending["event"]] = pending["writer"]
                self.save(pending)
                self.github.comment(self.repo, self.number, pending["body"])
                break
            cursor = page["pageInfo"]["startCursor"]
            if not cursor or variables["before"] == cursor:
                raise GitHubError("Blocker receipt history did not advance")
            variables["before"] = cursor
        self.save(None)


@contextmanager
def receipts(github, repo, number):
    key = sha256(f"{repo.casefold()}#{number}".encode()).hexdigest()
    try:
        with host_lock(f"blockers-{key}"):
            journal = Receipts(github, repo, number)
            journal.resume()
            yield journal
    except (AccountsStoreError, StoreError) as error:
        raise GitHubError("Could not access Fleet blocker receipts") from error


def add_blocker(github, issue, blocker, ref, journal):
    if journal:
        before = github.graphql(BEFORE, {"issue": issue["id"]})
        if any(node["id"] == blocker for node in before["node"]["blockedBy"]["nodes"]):
            return
        previous = [node["id"] for node in before["node"]["timelineItems"]["nodes"]]
        writer = before["viewer"]["id"]
    reply = github.graphql(ADD_BLOCKED_BY, {"issue": issue["id"], "blocker": blocker})
    target = (reply.get("addBlockedBy") or {}).get("issue") or {}
    if target.get("id") != issue["id"]:
        raise GitHubError(f"GitHub did not confirm the blocked-by edge for {ref[0]}#{ref[1]}")
    if journal:
        events = (target.get("timelineItems") or {}).get("nodes") or []
        if (not events or events[-1]["id"] in previous or [event["id"] for event in events[:-1]] != previous
                or (events[-1].get("blockingIssue") or {}).get("id") != blocker
                or (events[-1].get("actor") or {}).get("id") != writer):
            raise GitHubError(f"GitHub did not confirm the add event for {ref[0]}#{ref[1]}")
        event = events[-1]["id"]
        journal.record(issue["id"], receipt(event), event, writer)


def remove_blocker(journal, issue, blocker, event, writer):
    reply = journal.github.graphql(REMOVE_BLOCKED_BY, {"issue": issue, "blocker": blocker["id"]})
    result = reply.get("removeBlockedBy") or {}
    if ((result.get("issue") or {}).get("id") != issue
            or (result.get("blockingIssue") or {}).get("id") != blocker["id"]):
        raise GitHubError("GitHub did not confirm the blocked-by removal")
    ref = f"{blocker['repository']['nameWithOwner']}#{blocker['number']}"
    marker = event or uuid4().hex
    journal.record(issue, f"Fleet removed the blocked-by link to {ref}. <!-- fleet-unblocked:{marker} -->", writer=writer)
