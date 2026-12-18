import json
import os
import sys
from pathlib import Path
from urllib.error import URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from fleet.config.machine import load_machine
from fleet.config.project import load_project
from fleet.github.blockers import unblock
from fleet.github.client import GitHub, GitHubError
from fleet.github.ticket_publish import publish_manual
from fleet.github.tickets import TicketFailed, TicketRefused
from fleet.ticket_contract import audit_report, manual_brief


def add_parser(verbs):
    parser = verbs.add_parser("ticket", help="create a ticket, remove a blocker or audit tickets")
    parser.add_argument("--project", help="tracked repository, as owner/name or name")
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--body-file", type=Path)
    action.add_argument("--unblock", type=int, help="ticket number in --project or the current checkout")
    action.add_argument("--audit", action="store_true", help="report incomplete tickets without changing them")
    parser.add_argument("--blocker", type=int, help="same-project blocker to remove with --unblock")
    parser.add_argument("--reason", help="explanation to include in the unblock comment")
    parser.add_argument("--type", choices=("Feature", "Task", "Bug"), help="native issue type (default Task)")
    parser.add_argument("--issue", type=int, help="resume a ticket whose issue was already created")
    parser.set_defaults(run_ticket=run)


def run(args):
    try:
        if args.type and not args.body_file:
            raise TicketRefused("--type requires --body-file")
        if args.audit:
            print(json.dumps(audit(args), indent=2))
            return 0
        if args.unblock is not None:
            if args.issue is not None or args.unblock <= 0 or not args.blocker or args.blocker < 0:
                raise TicketRefused("--unblock requires positive ticket and --blocker numbers and no --issue")
            repo, _ = project(args.project or load_project(Path.cwd())["repository"])
            removed = unblock(GitHub(), repo, args.unblock, args.blocker, (args.reason or "").strip())
            message = (f"Removed #{args.blocker} from #{args.unblock}" if removed else
                       f"#{args.unblock} is not blocked by #{args.blocker}. No change.")
            print(json.dumps({"number": args.unblock, "blocker": args.blocker, "removed": removed, "message": message}))
            return 0
        if not args.project or args.blocker is not None or args.reason is not None:
            raise TicketRefused("--body-file requires --project and cannot be used with --blocker or --reason")
        text = args.body_file.read_text(encoding="utf-8")
        if args.issue is not None and args.issue <= 0:
            raise TicketRefused("--issue must be positive")
        role = args.type or "Task"
        title, body, fields, labels = manual_brief(text, role, load_machine()["tiers"])
        repo, board = project(args.project)
        result = publish_manual(GitHub(), repo, board, milestones(repo), title, body, fields, role, labels, args.issue)
        announce(repo, result["number"])
    except TicketFailed as failure:
        report = {"error": str(failure), "done": failure.done}
        if failure.issue:
            report |= {"number": failure.issue["number"], "url": failure.issue["url"],
                       "resume": f"fleet ticket --project {args.project} --type {role} --body-file {args.body_file} "
                                 f"--issue {failure.issue['number']}"}
        print(json.dumps(report), file=sys.stderr)
        return 1
    except (TicketRefused, GitHubError, OSError, ValueError) as error:
        print(f"fleet ticket: {error}", file=sys.stderr)
        return 1
    print(json.dumps(result))
    return 0


def audit(args):
    if any(value is not None for value in (args.issue, args.blocker, args.reason)):
        raise TicketRefused("--audit takes only --project")
    repo, _ = project(args.project or load_project(Path.cwd())["repository"])
    sample = tracking("issues", repo=repo)
    if not isinstance(sample.get("data"), list):
        raise TicketRefused("issues are not available from tracking yet")
    if any("contract" not in row for row in sample["data"]):
        raise TicketRefused("the tracking service returns no ticket contract; restart fleet serve on this version")
    return audit_report(repo, sample)


def announce(repo, number):
    try:
        tracking("issues", repo=repo, number=number)
    except TicketRefused as error:
        print(f"fleet ticket: tracking has not read {repo}#{number} yet: {error}",
              file=sys.stderr)


def project(name):
    entry = tracked_project(name)
    return entry["repository"], entry["board"]


def tracked_project(name):
    projects = [entry for entry in tracking("projects")
                if name.casefold() in (entry["repository"].casefold(), entry["repository"].split("/")[1].casefold())]
    if len(projects) != 1:
        raise TicketRefused(f"project {name!r} is not tracked")
    return projects[0]


def milestones(repo):
    sample = tracking("milestones", repo=repo)
    if sample.get("stale") or not isinstance(sample.get("data"), dict):
        raise TicketRefused("milestones are not available from tracking yet")
    return sample["data"].values()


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
