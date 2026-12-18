from fleet.github.client import GitHubError
from fleet.post_signature import FLEET

LINKS = """
query BlockerLinks($owner: String!, $name: String!, $number: Int!, $after: String) {
  viewer { login }
  repository(owner: $owner, name: $name) {
    issue(number: $number) {
      id
      blockedBy(first: 100, after: $after) {
        nodes { id number repository { nameWithOwner } }
        pageInfo { hasNextPage endCursor }
      }
    }
  }
}
"""
REMOVE = """
mutation RemoveBlockedBy($issue: ID!, $blocker: ID!) {
  removeBlockedBy(input: {issueId: $issue, blockingIssueId: $blocker}) {
    issue { id } blockingIssue { id }
  }
}
"""


def unblock(github, repo, number, blocker, reason):
    owner, name = repo.split("/")
    variables = {"owner": owner, "name": name, "number": number, "after": None}
    seen = set()
    while True:
        data = github.graphql(LINKS, variables)
        issue = (data.get("repository") or {}).get("issue")
        if not issue:
            raise GitHubError(f"Cannot read {repo}#{number}")
        page = issue["blockedBy"]
        match = next((node for node in page["nodes"] if node["number"] == blocker
                      and node["repository"]["nameWithOwner"].casefold() == repo.casefold()), None)
        if match:
            break
        if not page["pageInfo"]["hasNextPage"]:
            return False
        cursor = page["pageInfo"]["endCursor"]
        if not cursor or cursor in seen:
            raise GitHubError("GitHub did not advance the blocker list")
        seen.add(cursor)
        variables["after"] = cursor

    requester = data["viewer"]["login"]
    reply = github.graphql(REMOVE, {"issue": issue["id"], "blocker": match["id"]})
    result = reply.get("removeBlockedBy") or {}
    if ((result.get("issue") or {}).get("id") != issue["id"]
            or (result.get("blockingIssue") or {}).get("id") != match["id"]):
        raise GitHubError("GitHub did not confirm the blocked-by removal")
    why = reason or f"The orchestrator requested that this ticket proceed without waiting for #{blocker}."
    try:
        github.comment(repo, number, f"Fleet removed #{blocker} as a blocker at {requester}'s request. {why}", by=FLEET)
    except GitHubError as error:
        raise GitHubError(f"Removed #{blocker} from #{number}, but the comment failed: {error}") from error
    return True
