"""Publish one ticket: the issue, its parent, its board card in Todo and its blockers.

Every step after the issue is skipped when GitHub already shows it, so a run that
failed partway resumes from the created issue number.
"""

from fleet.github.client import GitHubError

TASK_BRANCHES = ("task/", "feasibility/")

ISSUE_STATE = """id number url parent { id }
projectItems(first: 50) { nodes { id project { id } } }
blockedBy(first: 100) { nodes { id } }"""
ADD_SUB_ISSUE = """
mutation AddSubIssue($parent: ID!, $child: ID!) {
  addSubIssue(input: {issueId: $parent, subIssueId: $child, replaceParent: true}) { subIssue { id } }
}
"""
ADD_CARD = """
mutation AddCard($project: ID!, $issue: ID!) {
  addProjectV2ItemById(input: {projectId: $project, contentId: $issue}) { item { id } }
}
"""
READ_CARDS = """
query Cards($issue: ID!) {
  node(id: $issue) { ... on Issue { projectItems(first: 50) { nodes { id project { id } } } } }
}
"""
ADD_BLOCKED_BY = """
mutation AddBlockedBy($issue: ID!, $blocker: ID!) {
  addBlockedBy(input: {issueId: $issue, blockingIssueId: $blocker}) { issue { id } }
}
"""


class TicketRefused(ValueError):
    pass


class TicketFailed(RuntimeError):
    def __init__(self, message, issue, done):
        super().__init__(message)
        self.issue = issue
        self.done = done


def task_branch_problem(branch):
    if not branch.startswith(TASK_BRANCHES):
        prefix, slash, _ = branch.partition("/")
        covered = ", ".join(f"{name}**" for name in TASK_BRANCHES)
        return f"branch prefix {prefix + slash!r} is outside task CI coverage ({covered})"


def publish(github, repo, board, *, title, body, milestone, parent=None, blockers=(), resume=None):
    """Return {"number", "url"}; refs are (owner/name, number) pairs, milestone a number."""
    project, ids, issue = _resolve(github, repo, board, [parent, *blockers] if parent else list(blockers), resume)
    done = []
    try:
        if issue is None:
            created = github.rest("POST", f"repos/{repo}/issues",
                                  {"title": title, "body": body, "milestone": milestone, "type": "Task"})
            issue = {"id": created["node_id"], "number": created["number"], "url": created["html_url"],
                     "parent": None, "projectItems": {"nodes": []}, "blockedBy": {"nodes": []}}
            done.append("issue")
        if parent and (issue["parent"] or {}).get("id") != ids[parent]:
            github.graphql(ADD_SUB_ISSUE, {"parent": ids[parent], "child": issue["id"]})
            done.append("parent")
        item = _card(issue["projectItems"], project)
        if item is None:
            item = _add_card(github, project, issue["id"])
            done.append("card")
        github.set_card_field(item, "status", "Todo")
        done.append("status")
        present = {node["id"] for node in issue["blockedBy"]["nodes"]}
        for ref in dict.fromkeys(blockers):
            if ids[ref] not in present:
                github.graphql(ADD_BLOCKED_BY, {"issue": issue["id"], "blocker": ids[ref]})
                done.append(f"blocked by {ref[0]}#{ref[1]}")
    except (RuntimeError, KeyError, TypeError, ValueError) as error:
        raise TicketFailed(str(error) or type(error).__name__, issue, done) from error
    return {"number": issue["number"], "url": issue["url"]}


def _resolve(github, repo, board, refs, resume):
    """Look up the node ids the writes need; refuse before any write when one is missing."""
    params, fields = ["$owner: String!", "$board: Int!"], [
        "owner: repositoryOwner(login: $owner) { ... on ProjectV2Owner { projectV2(number: $board) { id } } }"]
    variables = {"owner": repo.split("/")[0], "board": board}
    refs = list(dict.fromkeys(refs))
    targets = [(f"r{index}", ref, "id") for index, ref in enumerate(refs)]
    if resume:
        targets.append(("target", (repo, resume), ISSUE_STATE))
    for alias, (ref_repo, number), selection in targets:
        owner, name = ref_repo.split("/")
        variables |= {f"{alias}o": owner, f"{alias}n": name, f"{alias}i": number}
        params += [f"${alias}o: String!", f"${alias}n: String!", f"${alias}i: Int!"]
        fields.append(f"{alias}: repository(owner: ${alias}o, name: ${alias}n) "
                      f"{{ issue(number: ${alias}i) {{ {selection} }} }}")
    query = f"query Resolve({', '.join(params)}) {{ {' '.join(fields)} }}"
    data, _ = github.graphql(query, variables, partial=True)
    project = (data.get("owner") or {}).get("projectV2")
    if not project:
        raise TicketRefused(f"board {board} not found for {variables['owner']}")
    found = {}
    for alias, (ref_repo, number), _ in targets:
        issue = (data.get(alias) or {}).get("issue")
        if not issue:
            raise TicketRefused(f"issue {ref_repo}#{number} not found")
        found[alias] = issue
    issue = found.pop("target", None)
    return project["id"], {ref: found[f"r{index}"]["id"] for index, ref in enumerate(refs)}, issue


def _card(items, project):
    return next((node["id"] for node in items["nodes"] if node["project"]["id"] == project), None)


def _add_card(github, project, issue):
    try:
        return github.graphql(ADD_CARD, {"project": project, "issue": issue})["addProjectV2ItemById"]["item"]["id"]
    except GitHubError:
        # The board may add a new issue by itself between the read and this write.
        item = _card(github.graphql(READ_CARDS, {"issue": issue})["node"]["projectItems"], project)
        if item is None:
            raise
        return item
