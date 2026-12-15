import re

from fleet.github.client import GitHubError

BLOCKED_BY = re.compile(r"^([^\S\n]*Blocked by:[^\S\n]*)(.*)$", re.M)
REF = re.compile(r"(?:([\w.-]+/[\w.-]+))?#(\d{1,18})")

LINKS = """
query BlockerLinks($owner: String!, $name: String!, $number: Int!, $after: String) {
  viewer { login }
  repository(owner: $owner, name: $name) {
    issue(number: $number) {
      id
      body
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


def named_blockers(body, repo):
    line = BLOCKED_BY.search(body or "")
    if not line or line[2].strip().casefold() == "none":
        return []
    matches = [REF.fullmatch(text.strip().strip("`").strip()) for text in line[2].split(",")]
    return [(match[1] or repo, int(match[2])) for match in matches if match]


def without_blocker(body, repo, blocker):
    line = BLOCKED_BY.search(body or "")
    if not line:
        return body
    texts = [text.strip() for text in line[2].split(",")]
    kept = [text for text in texts if not _names(text, repo, blocker)]
    if len(kept) == len(texts):
        return body
    return f"{body[:line.start()]}{line[1]}{', '.join(kept) or 'none'}{body[line.end():]}"


def _names(text, repo, blocker):
    match = REF.fullmatch(text.strip("`").strip())
    return bool(match) and int(match[2]) == blocker and (match[1] or repo).casefold() == repo.casefold()


def unblock(github, repo, number, blocker, reason):
    owner, name = repo.split("/")
    variables = {"owner": owner, "name": name, "number": number, "after": None}
    seen, body = set(), None
    while True:
        data = github.graphql(LINKS, variables)
        issue = (data.get("repository") or {}).get("issue")
        if not issue:
            raise GitHubError(f"Cannot read {repo}#{number}")
        if body is None:
            body = issue.get("body") or ""
        page = issue["blockedBy"]
        match = next((node for node in page["nodes"] if node["number"] == blocker
                      and node["repository"]["nameWithOwner"].casefold() == repo.casefold()), None)
        if match or not page["pageInfo"]["hasNextPage"]:
            break
        cursor = page["pageInfo"]["endCursor"]
        if not cursor or cursor in seen:
            raise GitHubError("GitHub did not advance the blocker list")
        seen.add(cursor)
        variables["after"] = cursor

    cleaned = without_blocker(body, repo, blocker)
    if match is None and cleaned == body:
        return False
    if cleaned != body:
        github.rest("PATCH", f"repos/{repo}/issues/{number}", {"body": cleaned})
    if match:
        reply = github.graphql(REMOVE, {"issue": issue["id"], "blocker": match["id"]})
        result = reply.get("removeBlockedBy") or {}
        if ((result.get("issue") or {}).get("id") != issue["id"]
                or (result.get("blockingIssue") or {}).get("id") != match["id"]):
            raise GitHubError("GitHub did not confirm the blocked-by removal")
    requester = data["viewer"]["login"]
    why = reason or f"The orchestrator requested that this ticket proceed without waiting for #{blocker}."
    try:
        github.comment(repo, number, f"Fleet removed #{blocker} as a blocker at {requester}'s request. {why}")
    except GitHubError as error:
        raise GitHubError(f"Removed #{blocker} from #{number}, but the comment failed: {error}") from error
    return True
