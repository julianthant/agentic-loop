import os
import sys
from argparse import ArgumentParser
from pathlib import Path

from fleet.cli import lease
from fleet.orca.advisor import ADVISOR_MARKER
from fleet.orca.worker_environment import export_environment
from fleet.store.accounts import AccountsStoreError


def main(argv=None):
    try:
        command = list(sys.argv[1:] if argv is None else argv)
        if command[:1] not in (["start"], ["restart"], ["release"], ["health"]) and command[:2] not in (
                ["lease", "bind"], ["lease", "unbind"], ["lease", "show"]):
            retry = command[:2] in (["verdict", "PUSH"], ["verdict", "FIX"])
            if binding := export_environment(lease.require_claim, receipt=retry):
                from fleet.cli.verdict import published_receipt

                return published_receipt(binding["FLEET_REPO"], int(binding["FLEET_ISSUE"]),
                                         {"dispatch": binding["FLEET_DISPATCH_ID"],
                                          "terminal": os.environ["ORCA_TERMINAL_HANDLE"]}, binding.get("FLEET_API_URL"))
    except AccountsStoreError as error:
        receiving = command[:1] == ["handoff"] and any(arg.partition("=")[0] == "--dispatch" for arg in command)
        if command[:1] != ["review"] and not receiving:
            print(f"fleet: {error}", file=sys.stderr)
            return 1
    version_file = Path(__file__).resolve().parents[2] / "VERSION"
    version = f"fleet {version_file.read_text(encoding='utf-8').strip()}"

    parser = ArgumentParser(prog="fleet")
    parser.add_argument("--version", action="version", version=version)
    verbs = parser.add_subparsers(dest="verb", required=True)
    verbs.add_parser("status", help="print the framework version")
    lease.add_parser(verbs)

    from fleet.cli import health, serve

    health.add_parser(verbs)
    serve.add_parser(verbs)

    from fleet.cli import loop

    loop.add_parser(verbs)

    from fleet.cli import cards, ticket

    cards.add_parser(verbs)
    ticket.add_parser(verbs)
    from fleet.cli import ask, custody, done, runner, skip_ci, test_slot, track, watch

    for verb in (track, watch, ask, test_slot, done, custody, runner, skip_ci):
        verb.add_parser(verbs)
    from fleet.cli import audit, findings, force_land, plan, redirect_wait, release, reroute, restart, settle_round, start, ticket_check

    for verb in (start, restart, reroute, redirect_wait, release, settle_round, force_land, plan, audit, ticket_check, findings):
        verb.add_parser(verbs)
    from fleet.cli import decisions, handoff, landing, review_history

    handoff.add_parser(verbs)
    decisions.add_parser(verbs)
    landing.add_parser(verbs)
    review_history.add_parser(verbs)

    from fleet.cli import advise, ci, review, verdict

    advise.add_parser(verbs, "advise")
    advise.add_parser(verbs, "escalate")
    ci.add_parser(verbs)
    review.add_parser(verbs)
    verdict.add_parser(verbs)
    from fleet.cli import cleanup, close_spawned, finish

    for verb in (finish, cleanup, close_spawned):
        verb.add_parser(verbs)
    from fleet.cli import install

    install.add_parser(verbs)
    args = parser.parse_args(argv)
    cwd = Path.cwd()
    if os.environ.get("FLEET_ROLE") == "advisor" or any(
        (path / ADVISOR_MARKER).is_file() for path in (cwd, *cwd.parents)
    ):
        heartbeat = args.verb == "lease" and args.role == "advisor"
        diagnosis = args.verb == "verdict" and args.verdict == "DIAGNOSIS"
        if args.verb == "lease" and args.action == "hook" and not heartbeat:
            return 0
        if not (heartbeat or diagnosis):
            print("fleet: an advisor is read-only. Use fleet lease update or fleet verdict DIAGNOSIS.", file=sys.stderr)
            return 1
    if hasattr(args, "run_install"):
        return args.run_install(args)
    if args.verb in ("force-land", "redirect-wait", "batch") or getattr(args, "operator_shell", False):
        if any(os.environ.get(key) for key in ("FLEET_ROLE", "FLEET_ISSUE", "FLEET_DISPATCH_ID")):
            print(f"fleet {args.verb}: use a private operator shell outside a worker session.", file=sys.stderr)
            return 1
        if os.environ.get("ORCA_AGENT_LAUNCH_TOKEN"):
            print(f"fleet {args.verb}: use a private operator shell outside Orca.", file=sys.stderr)
            return 1
    if args.verb in ("reroute", "settle-round", "decisions") and os.environ.get("FLEET_ROLE") in {"coder", "reviewer"}:
        print(f"fleet {args.verb}: this control is for the operator.", file=sys.stderr)
        return 1
    if hasattr(args, "run_control"):
        return args.run_control(args)
    if args.verb in ("advise", "escalate"):
        return args.run_advise(args)
    if args.verb in ("ci", "review", "verdict"):
        return getattr(args, f"run_{args.verb}")(args)
    if args.verb in ("track", "watch", "ask", "finish", "cleanup", "done", "runner"):
        return getattr(args, f"run_{args.verb}")(args)
    if args.verb == "test-slot":
        return args.run_test_slot(args)
    if args.verb == "custody":
        return args.run_custody(args)
    if args.verb == "skip-ci":
        return args.run_skip_ci(args)
    if args.verb == "close-spawned":
        return args.run_close_spawned(args)
    if args.verb == "serve":
        return args.run_serve(args)
    if args.verb == "loop":
        return args.run_loop(args)
    if hasattr(args, "run_lease"):
        return args.run_lease(args)
    if args.verb == "lease":
        return lease.update(args)
    if args.verb == "ticket":
        return args.run_ticket(args)
    print(version)
    return 0
