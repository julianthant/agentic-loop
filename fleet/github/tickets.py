import re

from fleet.config.project import is_pathspec
from fleet.github.client import CARD_FIELD, GitHubError
from fleet.github.labels import add_labels, ensure_label
from fleet.post_signature import unsigned

TASK_BRANCHES = ("task/", "feasibility/")
REQUIRED = ("Outcome", "Stop when", "Owned paths", "Branch", "Checks", "Skills", "Kind", "Tier", "Milestone")
OPTIONAL = ("Parent", "Blocked by")
LABEL = re.compile(rf"^({'|'.join(REQUIRED + OPTIONAL)}):(.*)$")
REF = re.compile(r"(?:([\w.-]+/[\w.-]+))?#(\d+)")


ISSUE_STATE = """id number url state milestone { number } parent { id }
projectItems(first: 50) { nodes { id project { id } } }
blockedBy(first: 100) { nodes { id } }"""
ADD_SUB_ISSUE = """mutation AddSubIssue($parent: ID!, $child: ID!) {
  addSubIssue(input: {issueId: $parent, subIssueId: $child, replaceParent: true}) { subIssue { id } }
}"""
ADD_CARD = """mutation AddCard($project: ID!, $issue: ID!) {
  addProjectV2ItemById(input: {projectId: $project, contentId: $issue}) { item { id } }
}"""
READ_CARDS = """query Cards($issue: ID!) {
  node(id: $issue) { ... on Issue { projectItems(first: 50) { nodes { id project { id } } } } }
}"""
FILED_ISSUES = """
query FiledIssues($owner: String!, $name: String!, $after: String) {
  repository(owner: $owner, name: $name) {
    issues(first: 100, after: $after) {
      nodes {
        number state body viewerDidAuthor labels(first: 100) { nodes { name } }
        timelineItems(last: 100, itemTypes: [UNLABELED_EVENT]) {
          nodes { ... on UnlabeledEvent { label { name } } }
          pageInfo { hasPreviousPage startCursor }
        }
      }
      pageInfo { hasNextPage endCursor }
    }
  }
}
"""
UNLABELLED = """
query Unlabelled($owner: String!, $name: String!, $number: Int!, $before: String) {
  repository(owner: $owner, name: $name) {
    issue(number: $number) {
      timelineItems(last: 100, before: $before, itemTypes: [UNLABELED_EVENT]) {
        nodes { ... on UnlabeledEvent { label { name } } }
        pageInfo { hasPreviousPage startCursor }
      }
    }
  }
}
"""
RECEIPT = """
query Receipt($owner: String!, $name: String!, $number: Int!, $before: String) {
  repository(owner: $owner, name: $name) {
    issue(number: $number) {
      state body viewerDidAuthor labels(first: 100) { nodes { name } }
      comments(last: 100, before: $before) { nodes { body viewerDidAuthor } pageInfo { hasPreviousPage startCursor } }
    }
  }
}
"""
ADD_BLOCKED_BY = """mutation AddBlockedBy($issue: ID!, $blocker: ID!) {
  addBlockedBy(input: {issueId: $issue, blockingIssueId: $blocker}) { issue { id } }
}"""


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


def tier_kind_lines(body):
    found, unread = {"Tier": [], "Kind": []}, []
    for line in (body or "").splitlines():
        label, colon, value = line.partition(":")
        if colon and re.fullmatch(r"tier|kind", label.strip(), re.IGNORECASE):
            exact = label in found and value.startswith(" ")
            found[label].append(value.strip(" ")) if exact else unread.append(line)
    return found, unread


def ticket_fields(body, label=LABEL):
    found = {}
    for line in (body or "").splitlines():
        if match := label.match(line.strip()):
            found.setdefault(match[1], []).append(match[2].strip())
    return found


def ticket_lines(body):
    found = ticket_fields(body)
    for label in REQUIRED:
        if label not in found:
            raise TicketRefused(f"missing '{label}:' line")
    for label, values in found.items():
        if len(values) > 1:
            raise TicketRefused(f"'{label}:' occurs {len(values)} times")
        if not values[0]:
            raise TicketRefused(f"'{label}:' is empty")
    return {label: values[0] for label, values in found.items()}


def owned_pathspecs(body):
    match = re.search(r"^\s*Owned paths:(.*)$", body or "", re.M)
    if not match:
        return None
    value = match[1].strip()
    if value.lower() == "none":
        return []
    entries = [entry.strip().strip("`") for entry in value.split(",")]
    return entries if all(is_pathspec(entry) for entry in entries) else None


def ref(text, repo):
    match = REF.fullmatch(text.strip())
    if not match:
        raise TicketRefused(f"not an issue reference: {text.strip()!r}")
    try:
        return match[1] or repo, int(match[2])
    except ValueError as error:
        raise TicketRefused(f"issue number has too many digits ({len(match[2])})") from error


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


def parse(text):
    head, _, body = text.lstrip().partition("\n")
    if not head.startswith("# ") or not head[2:].strip():
        raise TicketRefused("the body file must start with a '# <title>' line")
    return head[2:].strip(), body.strip() + "\n", ticket_lines(body)


def create_ticket(github, text, project, milestones, *, resume=None, issue_type="Task", labels=(),
                  keep_status=False, milestone_title=None):
    title, body, lines = parse(text)
    check_branch(lines["Branch"])
    repo, board = project()
    refs = ticket_refs(lines, repo)
    return publish(github, repo, board, title=title, body=body,
                   milestone=milestone_number(milestones(repo), milestone_title or lines["Milestone"]),
                   parent=refs.get("Parent", [None])[0], blockers=refs.get("Blocked by", ()),
                   resume=resume, issue_type=issue_type, labels=labels, keep_status=keep_status)


def publish(github, repo, board, *, title, body, milestone, parent=None, blockers=(), resume=None,
            issue_type="Task", labels=(), keep_status=False):
    project, ids, issue = _resolve(github, repo, board, [parent, *blockers] if parent else list(blockers), resume)
    done = []
    try:
        landed = None
        if issue is None:
            for name in labels:
                ensure_label(github, repo, name)
            fields = {"title": title, "body": body, "milestone": milestone, "type": issue_type}
            created = github.rest("POST", f"repos/{repo}/issues", fields | ({"labels": list(labels)} if labels else {}))
            issue = {"id": created["node_id"], "number": created["number"], "url": created["html_url"],
                     "parent": None, "projectItems": {"nodes": []}, "blockedBy": {"nodes": []}}
            done.append("issue")
            landed = created.get("labels") or []
        if labels:
            _land_labels(github, repo, issue["number"], landed, labels)
            done.append("label")
        if parent and (issue["parent"] or {}).get("id") != ids[parent]:
            github.graphql(ADD_SUB_ISSUE, {"parent": ids[parent], "child": issue["id"]})
            done.append("parent")
        _add_blockers(github, issue, blockers, ids, done.append)
        item = _card(issue["projectItems"], project)
        if item is None:
            item = _add_card(github, project, issue["id"])
            done.append("card")
        if keep_status:
            _set_missing_status(github, project, item)
        else:
            github.set_card_field(item, "status", "Todo")
        done.append("status")
    except (RuntimeError, KeyError, TypeError, ValueError) as error:
        raise TicketFailed(str(error) or type(error).__name__, issue, done) from error
    return {"number": issue["number"], "url": issue["url"]}


def _earlier(timeline):
    info = timeline["pageInfo"]
    return info["startCursor"] if info["hasPreviousPage"] else None


def was_unlabelled(github, repo, row, label):
    if label in row["unlabelled"]:
        return True
    owner, name = repo.split("/")
    before = row["unlabelled_before"]
    while before is not None:
        timeline = github.graphql(UNLABELLED, {"owner": owner, "name": name, "number": row["number"],
                                               "before": before})["repository"]["issue"]["timelineItems"]
        if any(event["label"]["name"] == label for event in timeline["nodes"]):
            return True
        before = _earlier(timeline)
    return False


def filed_issues(github, repo):
    owner, name = repo.split("/")
    rows, after = [], None
    while True:
        page = github.graphql(FILED_ISSUES, {"owner": owner, "name": name, "after": after})["repository"]["issues"]
        rows += [node | {"labels": node["labels"]["nodes"],
                         "unlabelled": {event["label"]["name"] for event in node["timelineItems"]["nodes"]},
                         "unlabelled_before": _earlier(node["timelineItems"])}
                 for node in page["nodes"]]
        if not page["pageInfo"]["hasNextPage"]:
            return rows
        after = page["pageInfo"]["endCursor"]


def issue_receipt(github, repo, number, marker=None):
    owner, name = repo.split("/")
    before = None
    while True:
        issue = github.graphql(RECEIPT, {"owner": owner, "name": name, "number": number, "before": before})["repository"]["issue"]
        comments = issue["comments"]
        posted = marker is not None and any(
            node["viewerDidAuthor"] and unsigned(node["body"]).rstrip().endswith(marker) for node in comments["nodes"])
        if marker is None or posted or not comments["pageInfo"]["hasPreviousPage"]:
            return {"open": issue["state"] == "OPEN", "posted": posted,
                    "body": issue["body"] or "", "authored": issue["viewerDidAuthor"],
                    "labels": {label["name"] for label in issue["labels"]["nodes"]}}
        before = comments["pageInfo"]["startCursor"]


def _land_labels(github, repo, number, landed, labels):
    resumed = landed is None
    if resumed:
        landed = github.rest("GET", f"repos/{repo}/issues/{number}").get("labels") or []
    missing = set(labels) - {label["name"] for label in landed}
    add_labels(github, repo, number, missing, ensure=resumed)


def add_existing_ticket(github, repo, board, number, milestone, refs, save_attempt):
    blockers = refs.get("Blocked by", ())
    project, ids, issue = _resolve(github, repo, board, [*refs.get("Parent", ()), *blockers], number)
    if issue["state"] != "OPEN" or _card(issue["projectItems"], project):
        return
    if (issue["milestone"] or {}).get("number") != milestone:
        github.rest("PATCH", f"repos/{repo}/issues/{number}", {"milestone": milestone})
    _add_blockers(github, issue, blockers, ids)
    attempt = {"project": project, "issue": issue["id"]}
    save_attempt(attempt)
    item = _create_card(github, project, issue["id"])
    if not item:
        raise GitHubError("GitHub did not return the new card ID")
    _finish_admission(github, attempt, item, save_attempt)
    save_attempt(None)


def resume_existing_ticket(github, repo, board, number, attempt, save_attempt):
    project, _, issue = _resolve(github, repo, board, (), number)
    if issue["state"] != "OPEN" or project != attempt["project"] or issue["id"] != attempt["issue"]:
        return True
    item = _card(issue["projectItems"], project)
    known_item = attempt.get("item")
    if not item and known_item:
        raise GitHubError("GitHub did not list the admission card")
    if item and (known_item is None or item == known_item):
        _finish_admission(github, attempt, item, save_attempt)
    return bool(item)


def _finish_admission(github, attempt, item, save_attempt):
    if "item" not in attempt:
        save_attempt(attempt | {"item": item})
    _set_missing_status(github, attempt["project"], item)


def _set_missing_status(github, project, item):
    card = github.graphql(CARD_FIELD, {"item": item, "field": "Status"})["node"]
    if card is None:
        raise GitHubError("GitHub did not return the admission card")
    if (card["id"] == item and card["project"]["id"] == project
            and not card["isArchived"] and card["current"] is None):
        github.set_card_field(item, "status", "Todo")


def link_blockers(github, repo, number, blockers):
    _, ids, issue = _resolve(github, repo, None, blockers, number)
    if issue["state"] != "OPEN":
        return False
    _add_blockers(github, issue, blockers, ids)
    return True


def _add_blockers(github, issue, blockers, ids, record=None):
    present = {node["id"] for node in issue["blockedBy"]["nodes"]}
    for ref in dict.fromkeys(blockers):
        if ids[ref] not in present:
            reply = github.graphql(ADD_BLOCKED_BY, {"issue": issue["id"], "blocker": ids[ref]})
            if ((reply.get("addBlockedBy") or {}).get("issue") or {}).get("id") != issue["id"]:
                raise GitHubError(f"GitHub did not confirm the blocked-by edge for {ref[0]}#{ref[1]}")
            if record is not None:
                record(f"blocked by {ref[0]}#{ref[1]}")


def resolve_issues(github, repo, board, refs, resume, *, selection=ISSUE_STATE, manual=False):
    params, fields, variables = [], [], {}
    if board is not None:
        params += ["$owner: String!", "$board: Int!"]
        fields.append("owner: repositoryOwner(login: $owner) { ... on ProjectV2Owner { projectV2(number: $board) { id } } }")
        variables.update(owner=repo.split("/")[0], board=board)
    refs = list(dict.fromkeys(refs))
    if manual:
        params.append("$repo: String!")
        fields.append("repository(owner: $owner, name: $repo) { viewerPermission }")
        variables["repo"] = repo.split("/")[1]
    detail = "id state issueType { name }" if manual else "id"
    targets = [(f"r{index}", ref, detail) for index, ref in enumerate(refs)]
    if resume:
        targets.append(("target", (repo, resume), selection))
    for alias, (ref_repo, number), selection in targets:
        owner, name = ref_repo.split("/")
        variables |= {f"{alias}o": owner, f"{alias}n": name, f"{alias}i": number}
        params += [f"${alias}o: String!", f"${alias}n: String!", f"${alias}i: Int!"]
        fields.append(f"{alias}: repository(owner: ${alias}o, name: ${alias}n) "
                      f"{{ issue(number: ${alias}i) {{ {selection} }} }}")
    query = f"query Resolve({', '.join(params)}) {{ {' '.join(fields)} }}"
    data = github.graphql(query, variables) if manual else github.graphql(query, variables, partial=True)[0]
    project = (data.get("owner") or {}).get("projectV2")
    if board is not None and not project:
        raise TicketRefused(f"board {board} not found for {variables['owner']}")
    found = {}
    for alias, (ref_repo, number), _ in targets:
        issue = (data.get(alias) or {}).get("issue")
        if not issue:
            raise TicketRefused(f"issue {ref_repo}#{number} not found")
        found[alias] = issue
    rows = {ref: found[f"r{i}"] for i, ref in enumerate(refs)}
    return (project or {}).get("id"), rows, found.get("target"), data.get("repository")


def _resolve(github, repo, board, refs, resume):
    project, rows, issue, _ = resolve_issues(github, repo, board, refs, resume)
    return project, {ref: row["id"] for ref, row in rows.items()}, issue


def _card(items, project):
    return next((node["id"] for node in items["nodes"] if node["project"]["id"] == project), None)


def _create_card(github, project, issue):
    return github.graphql(ADD_CARD, {"project": project, "issue": issue})["addProjectV2ItemById"]["item"]["id"]


def _add_card(github, project, issue):
    try:
        return _create_card(github, project, issue)
    except GitHubError:
        item = _card(github.graphql(READ_CARDS, {"issue": issue})["node"]["projectItems"], project)
        if item is None:
            raise
        return item
