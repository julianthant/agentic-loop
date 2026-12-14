from fleet.github.client import GitHubError

ADD_BLOCKED_BY = """
mutation AddBlockedBy($issue: ID!, $blocker: ID!) {
  addBlockedBy(input: {issueId: $issue, blockingIssueId: $blocker}) {
    issue {
      id
      timelineItems(last: 1, itemTypes: [BLOCKED_BY_ADDED_EVENT]) {
        nodes { ... on BlockedByAddedEvent { id blockingIssue { id } } }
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
RECEIPT_PREFIX = "Fleet linked a body blocker "


def receipt(event):
    return f"{RECEIPT_PREFIX}<!-- fleet-blocker:{event} -->"


def add_blocker(github, issue, blocker, ref, repo):
    reply = github.graphql(ADD_BLOCKED_BY, {"issue": issue["id"], "blocker": blocker})
    target = (reply.get("addBlockedBy") or {}).get("issue") or {}
    if target.get("id") != issue["id"]:
        raise GitHubError(f"GitHub did not confirm the blocked-by edge for {ref[0]}#{ref[1]}")
    if repo:
        events = (target.get("timelineItems") or {}).get("nodes") or []
        if not events or (events[-1].get("blockingIssue") or {}).get("id") != blocker:
            raise GitHubError(f"GitHub did not confirm the add event for {ref[0]}#{ref[1]}")
        github.comment(repo, issue["number"], receipt(events[-1]["id"]))


def remove_blocker(github, repo, number, issue, blocker):
    reply = github.graphql(REMOVE_BLOCKED_BY, {"issue": issue, "blocker": blocker["id"]})
    result = reply.get("removeBlockedBy") or {}
    if ((result.get("issue") or {}).get("id") != issue
            or (result.get("blockingIssue") or {}).get("id") != blocker["id"]):
        raise GitHubError("GitHub did not confirm the blocked-by removal")
    ref = f"{blocker['repository']['nameWithOwner']}#{blocker['number']}"
    github.comment(repo, number, f"Fleet removed the blocked-by link to {ref}.")
