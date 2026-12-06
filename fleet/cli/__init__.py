"""Owns the fleet command and its verbs."""

from argparse import ArgumentParser
from pathlib import Path

from fleet.cli import lease


def main(argv=None):
    version_file = Path(__file__).resolve().parents[2] / "VERSION"
    version = f"fleet {version_file.read_text(encoding='utf-8').strip()}"

    parser = ArgumentParser(prog="fleet")
    parser.add_argument("--version", action="version", version=version)
    verbs = parser.add_subparsers(dest="verb", required=True)
    verbs.add_parser("status", help="print the framework version")
    lease.add_parser(verbs)

    from fleet.cli import serve

    serve.add_parser(verbs)

    from fleet.cli import loop

    loop.add_parser(verbs)

    from fleet.cli import ticket

    ticket.add_parser(verbs)
    from fleet.cli import ask, test_slot, track, watch

    for verb in (track, watch, ask, test_slot):
        verb.add_parser(verbs)
    from fleet.cli import audit, plan, release, reroute, restart, start, ticket_check

    for verb in (start, restart, reroute, release, plan, audit, ticket_check):
        verb.add_parser(verbs)
    from fleet.cli import handoff

    handoff.add_parser(verbs)

    from fleet.cli import review, verdict

    review.add_parser(verbs)
    verdict.add_parser(verbs)
    from fleet.cli import cleanup, close_spawned, finish

    for verb in (finish, cleanup, close_spawned):
        verb.add_parser(verbs)
    from fleet.cli import install

    install.add_parser(verbs)
    args = parser.parse_args(argv)
    if hasattr(args, "run_install"):
        return args.run_install(args)
    if hasattr(args, "run_control"):
        return args.run_control(args)
    if args.verb in ("review", "verdict"):
        return getattr(args, f"run_{args.verb}")(args)
    if args.verb in ("track", "watch", "ask", "finish", "cleanup"):
        return getattr(args, f"run_{args.verb}")(args)
    if args.verb == "test-slot":
        return args.run_test_slot(args)
    if args.verb == "close-spawned":
        return args.run_close_spawned(args)
    if args.verb == "serve":
        return args.run_serve(args)
    if args.verb == "loop":
        return args.run_loop(args)
    if args.verb == "lease":
        return lease.update(args)
    if args.verb == "ticket":
        return args.run_ticket(args)
    print(version)
    return 0
