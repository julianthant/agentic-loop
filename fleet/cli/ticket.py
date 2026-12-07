"""fleet ticket: publish one complete issue from a ticket body, or refuse it."""

import json
import os
import re
import sys
from pathlib import Path
from urllib.error import URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from fleet.github.client import GitHub, GitHubError
from fleet.github.tickets import TicketFailed, TicketRefused, publish, task_branch_problem
from fleet.loop.run.inputs import _branch

REQUIRED = ("Outcome", "Stop when", "Owned paths", "Branch", "Checks", "Skills", "Kind", "Tier", "Milestone")
OPTIONAL = ("Parent", "Blocked by")
LABEL = re.compile(rf"^({'|'.join(REQUIRED + OPTIONAL)}):(.*)$")
REF = re.compile(r"(?:([\w.-]+/[\w.-]+))?#(\d+)")


def add_parser(verbs):
    parser = verbs.add_parser("ticket", help="create a complete ticket issue from a body file")
    parser.add_argument("--project", required=True, help="tracked repository, as owner/name or name")
    parser.add_argument("--body-file", required=True, type=Path)
    parser.add_argument("--issue", type=int, help="resume a ticket whose issue was already created")
    parser.set_defaults(run_ticket=run)


def run(args):
    try:
        title, body, lines = parse(args.body_file.read_text(encoding="utf-8"))
        branch = _branch(f"Branch: {lines['Branch']}")
        if not branch:
            raise TicketRefused("'Branch:' must name a branch")
        if problem := task_branch_problem(branch):
            raise TicketRefused(problem)
        repo, board = project(args.project)
        refs = {label: [ref(text, repo) for text in lines[label].split(",")]
                for label in OPTIONAL if lines.get(label, "none").casefold() != "none"}
        if len(refs.get("Parent", ())) > 1:
            raise TicketRefused("'Parent:' names more than one issue")
        result = publish(GitHub(), repo, board, title=title, body=body,
                         milestone=milestone(repo, lines["Milestone"]),
                         parent=refs.get("Parent", [None])[0], blockers=refs.get("Blocked by", ()),
                         resume=args.issue)
    except TicketFailed as failure:
        report = {"error": str(failure), "done": failure.done}
        if failure.issue:
            report |= {"number": failure.issue["number"], "url": failure.issue["url"],
                       "resume": f"fleet ticket --project {args.project} --body-file {args.body_file} "
                                 f"--issue {failure.issue['number']}"}
        print(json.dumps(report), file=sys.stderr)
        return 1
    except (TicketRefused, GitHubError, OSError, ValueError) as error:
        print(f"fleet ticket: {error}", file=sys.stderr)
        return 1
    print(json.dumps(result))
    return 0


def parse(text):
    """Return the title, the issue body and each label's value; refuse a malformed ticket."""
    head, _, body = text.lstrip().partition("\n")
    if not head.startswith("# ") or not head[2:].strip():
        raise TicketRefused("the body file must start with a '# <title>' line")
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
    return head[2:].strip(), body.strip() + "\n", {label: values[0] for label, values in found.items()}


def ref(text, repo):
    match = REF.fullmatch(text.strip())
    if not match:
        raise TicketRefused(f"not an issue reference: {text.strip()!r}")
    return match[1] or repo, int(match[2])


def project(name):
    projects = [entry for entry in tracking("projects")
                if name.casefold() in (entry["repository"].casefold(), entry["repository"].split("/")[1].casefold())]
    if len(projects) != 1:
        raise TicketRefused(f"project {name!r} is not tracked")
    return projects[0]["repository"], projects[0]["board"]


def milestone(repo, title):
    sample = tracking("milestones", repo=repo)
    if sample.get("stale") or not isinstance(sample.get("data"), dict):
        raise TicketRefused("milestones are not available from tracking yet")
    numbers = [row["number"] for row in sample["data"].values() if row.get("title") == title and row.get("state") == "open"]
    if len(numbers) != 1:
        raise TicketRefused(f"no open milestone titled {title!r}")
    return numbers[0]


def tracking(route, **query):
    url = os.environ.get("FLEET_API_URL", "http://127.0.0.1:8790").rstrip("/") + f"/api/{route}"
    token = os.environ.get("FLEET_API_TOKEN")
    request = Request(url + (f"?{urlencode(query)}" if query else ""),
                      headers={"Authorization": f"Bearer {token}"} if token else {})
    try:
        with urlopen(request, timeout=10) as response:
            return json.load(response)
    except (URLError, OSError, ValueError) as error:
        raise TicketRefused(f"tracking API unavailable: {error}") from error
