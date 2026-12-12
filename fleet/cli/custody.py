import json
import os
import sys
from pathlib import Path

from fleet.cli.lease import _issue_number
from fleet.cli.start import controls
from fleet.cli.track import SESSION, TrackingError, api, session_arguments
from fleet.config.project import load_project
from fleet.store import custody, open_project


def add_parser(verbs):
    parser = verbs.add_parser("custody", help="take, mark started, release or reorder a named resource")
    actions = parser.add_subparsers(dest="action", required=True)
    take = actions.add_parser("take", help="take the resource or queue for it")
    started = actions.add_parser("started", help="mark the start of measurement on a held resource")
    session_arguments(started, ("repo", "issue"))
    take.add_argument("--reason", help="why the operator needs the resource")
    release = actions.add_parser("release", help="free the resource")
    for action in (take, release):
        action.add_argument("--operator", action="store_true", help="use the project operator's custody")
        for name in ("repo", "issue"):
            action.add_argument(f"--{name}", type=SESSION[name], default=os.environ.get(f"FLEET_{name.upper()}") or None)
    order = actions.add_parser("order", help="orchestrator: set the order of a resource's queue")
    for action in (take, started, release, order):
        action.add_argument("resource")
        action.set_defaults(run_custody=run)
    order.add_argument("issues", nargs="+", type=_issue_number)
    for action in (take, release, order):
        action.add_argument("--project", type=Path, default=Path(os.environ.get("FLEET_PROJECT") or "."),
                            metavar="PROJECT_ROOT", help="project checkout (default: here)")
        action.set_defaults(tracking=os.environ.get("FLEET_API_URL", "http://127.0.0.1:8790"))


def run(args):
    role = os.environ.get("FLEET_ROLE")
    if getattr(args, "operator", False):
        if role or args.issue:
            print("fleet custody: --operator requires a session without a worker role or issue", file=sys.stderr)
            return 1
        return _orchestrate(args, role)
    if args.action == "take" and args.reason is not None:
        print("fleet custody: --reason requires --operator", file=sys.stderr)
        return 1
    if args.action == "order" or args.action == "release" and role != "coder" and args.issue:
        return _orchestrate(args, role)
    owner = {"dispatch": os.environ.get("FLEET_DISPATCH_ID"), "terminal": os.environ.get("ORCA_TERMINAL_HANDLE")}
    if role != "coder" or not all((*owner.values(), args.repo, args.issue)):
        print("fleet custody: a coder session is required", file=sys.stderr)
        return 1
    try:
        result = api("custody", {"action": args.action, "resource": args.resource, **owner},
                     repo=args.repo, number=args.issue)
    except TrackingError as error:
        print(f"fleet custody: {error}", file=sys.stderr)
        return 1
    if args.action == "release":
        print(f"{args.resource} released")
        return 0
    if args.action == "started":
        print(f"{args.resource} measurement started")
        return 0
    return _report_take(args.resource, result, args.repo, operator=False)


def _report_take(resource, result, repo, *, operator):
    if result["granted"]:
        print(_granted(resource, result, operator))
        return 0
    holder = "operator" if result["holder"] == "operator" else f"{repo}#{result['holder']}"
    advice = ("Repeat the take command to check for a grant." if operator else
              "End your turn and wait: the loop mails you when you hold it.")
    print(f"waiting: {resource} held by {holder}; you are number {result['position']} in the queue. {advice}",
          file=sys.stderr)
    return 75


def _clock_text(result):
    elapsed, left, over = result["elapsed"], result["left"], result["over"]
    if left <= 0:
        return f"{elapsed:g} minutes elapsed, {over:g} minutes over"
    return f"{elapsed:g} minutes elapsed, {left:g} minutes left"


def _granted(resource, result, operator):
    flag = " --operator" if operator else ""
    instructions = f"Run fleet custody release {resource}{flag} when done."
    if result.get("quiet_start") is True:
        instructions = f"Run fleet custody started {resource} when measurement begins. {instructions}"
    if not {"budget", "elapsed", "left", "over"} <= result.keys():
        return f"{resource} granted. The time budget is unavailable from this tracking service. {instructions}"
    budget = result["budget"]
    if result.get("fresh") and not result["elapsed"] > 0:
        return f"{resource} granted for {budget:g} minutes. {instructions}"
    clock = _clock_text(result)
    if result.get("fresh"):
        return f"{resource} granted for {budget:g} minutes. {clock} of {budget:g}. {instructions}"
    return f"{resource}: {clock} of {budget:g}. {instructions}"


def _orchestrate(args, role):
    if role in ("coder", "reviewer"):
        print(f"fleet custody {args.action}: this control is for the orchestrator.", file=sys.stderr)
        return 1
    try:
        c = controls(args)
        if args.action != "order" and args.repo and args.repo.casefold() != c.project.repository.casefold():
            raise ValueError("--repo does not match the selected project repository")
        with open_project(c.project.database) as store:
            if args.action == "order":
                result = custody.reorder(store, args.resource, args.issues)
            elif args.action == "take":
                entry = load_project(c.project.root).get("custody", {}).get(args.resource)
                result = custody.operator_take(store, args.resource, args.reason or "", acquire=entry is not None,
                                               budget=custody.budget_minutes(entry))
            elif args.operator:
                custody.operator_release(store, args.resource)
                result = custody.listing(store, args.resource)
            else:
                custody.force_release(store, args.resource, args.issue)
                result = custody.listing(store, args.resource)
        c.accounts.request_check("loop", follow_up=True)
    except (custody.NotHolder, RuntimeError, OSError, ValueError) as error:
        print(f"fleet custody: {error}", file=sys.stderr)
        return 1
    if args.action == "take":
        return _report_take(args.resource, result, c.project.repository, operator=True)
    print(json.dumps({"resource": args.resource, **result}))
    return 0
