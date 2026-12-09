
from fleet.cli.start import add_common, controls
from fleet.cli.track import _text
from fleet.loop.mail.settle import settle_by_hand
from fleet.store import DecisionsStore


def add_parser(verbs):
    parser = verbs.add_parser("decisions", help="orchestrator: manage the Needs a decision list")
    actions = parser.add_subparsers(dest="action", required=True)
    settle = actions.add_parser("settle", help="settle one decision nobody needs to act on")
    settle.add_argument("message_id")
    settle.add_argument("--reason", required=True, type=_text, help="why the decision is settled; it is logged")
    add_common(settle, _settle)


def _settle(args, c):
    lines = []
    if not settle_by_hand(DecisionsStore(c.accounts.path), args.message_id, args.reason, lines.append):
        raise ValueError(f"no decision {args.message_id}")
    return {"settled": args.message_id, "reason": args.reason, "log": lines}
