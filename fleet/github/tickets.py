"""Publish one ticket: the issue, its parent, its board card in Todo and its blockers.

Every step after the issue is skipped when GitHub already shows it, so a run that
failed partway resumes from the created issue number.
"""

import re

from fleet.github.client import GitHubError

TASK_BRANCHES = ("task/", "feasibility/")
REQUIRED = ("Outcome", "Stop when", "Owned paths", "Branch", "Checks", "Skills", "Kind", "Tier", "Milestone")
OPTIONAL = ("Parent", "Blocked by")
LABEL = re.compile(rf"^({'|'.join(REQUIRED + OPTIONAL)}):(.*)$")
REF = re.compile(r"(?:([\w.-]+/[\w.-]+))?#(\d+)")


ISSUE_STATE = """id number url state milestone { number } parent { id }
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


def ticket_lines(body):
    found = {}
    for line in body.splitlines():
        if match := LABEL.match(line.strip()):
            found.setdefault(match[1], []).append(match[2].strip())
    for label in REQUIRED:
        if label not in found:
            raise TicketRefused(f"missing '{label}:' line")
    for label, values in found.items():
        if len(values) > 1:
            raise TicketRefused(f"'{label}:' occurs {len(values)} times")
        if not values[0]:
            raise TicketRefused(f"'{label}:' is empty")
    return {label: values[0] for label, values in found.items()}


def ref(text, repo):
    match = REF.fullmatch(text.strip())
    if not match:
        raise TicketRefused(f"not an issue reference: {text.strip()!r}")
    return match[1] or repo, int(match[2])


def branch_name(value):
    match = re.match(r"`([^`]+)`|[^\s`]+", value or "")
    return (match.group(1) or match.group().rstrip(".,;:")).strip() if match else None


def check_branch(value):
    branch = branch_name(value.strip().strip("`").strip())
    if not branch:
        raise TicketRefused("'Branch:' must name a branch")
    if problem := task_branch_problem(branch):
        raise TicketRefused(problem)


def ticket_refs(lines, repo):
    refs = {label: [ref(text, repo) for text in lines[label].split(",")]
            for label in OPTIONAL if lines.get(label, "none").casefold() != "none"}
    if len(refs.get("Parent", ())) > 1:
        raise TicketRefused("'Parent:' names more than one issue")
    return refs


def milestone_number(rows, title):
    numbers = [row["number"] for row in rows if row.get("title") == title and row.get("state") == "open"]
    if len(numbers) != 1:
        raise TicketRefused(f"no open milestone titled {title!r}")
    return numbers[0]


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
        for ref in _missing_blockers(issue, blockers, ids):
            github.graphql(ADD_BLOCKED_BY, {"issue": issue["id"], "blocker": ids[ref]})
            done.append(f"blocked by {ref[0]}#{ref[1]}")
    except (RuntimeError, KeyError, TypeError, ValueError) as error:
        raise TicketFailed(str(error) or type(error).__name__, issue, done) from error
    return {"number": issue["number"], "url": issue["url"]}


def add_existing_ticket(github, repo, board, number, milestone, refs, save_card):
    blockers = refs.get("Blocked by", ())
    project, ids, issue = _resolve(github, repo, board, [*refs.get("Parent", ()), *blockers], number)
    if issue["state"] != "OPEN" or _card(issue["projectItems"], project):
        return
    if (issue["milestone"] or {}).get("number") != milestone:
        github.rest("PATCH", f"repos/{repo}/issues/{number}", {"milestone": milestone})
    for ref in _missing_blockers(issue, blockers, ids):
        github.graphql(ADD_BLOCKED_BY, {"issue": issue["id"], "blocker": ids[ref]})
    item = _create_card(github, project, issue["id"])
    save_card(item)
    github.set_card_field(item, "status", "Todo")
    save_card(None)


def _missing_blockers(issue, blockers, ids):
    present = {node["id"] for node in issue["blockedBy"]["nodes"]}
    return (ref for ref in dict.fromkeys(blockers) if ids[ref] not in present)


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


def _create_card(github, project, issue):
    return github.graphql(ADD_CARD, {"project": project, "issue": issue})["addProjectV2ItemById"]["item"]["id"]


def _add_card(github, project, issue):
    try:
        return _create_card(github, project, issue)
    except GitHubError:
        # The board may add a new issue by itself between the read and this write.
        item = _card(github.graphql(READ_CARDS, {"issue": issue})["node"]["projectItems"], project)
        if item is None:
            raise
        return item
