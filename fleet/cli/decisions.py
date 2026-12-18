from fleet.cli.start import add_common
from fleet.cli.track import _text
from fleet.loop.mail.settle import settle_by_hand
from fleet.store import DecisionsStore


def add_parser(verbs):
    parser = verbs.add_parser("decisions", help="operator: answer or settle items on the Needs a decision list")
    actions = parser.add_subparsers(dest="action", required=True)
    answer = actions.add_parser("answer", help="answer a worker question; the loop relays it to the worker")
    answer.add_argument("message_id")
    answer.add_argument("--text", required=True, type=_text, help="the answer the worker receives")
    add_common(answer, _answer)
    settle = actions.add_parser("settle", help="settle one decision nobody needs to act on")
    settle.add_argument("message_id")
    settle.add_argument("--reason", required=True, type=_text, help="why the decision is settled; it is logged")
    add_common(settle, _settle)


def _answer(args, c):
    state = DecisionsStore(c.accounts.path).answer_question(args.message_id, args.text)
    if state is None:
        raise ValueError(f"no decision {args.message_id}")
    if state not in ("answered", "answered already"):
        raise ValueError(f"{args.message_id} is a {state}, not a worker question; settle it instead")
    return {"answered": args.message_id, "state": state}


def _settle(args, c):
    lines = []
    if not settle_by_hand(DecisionsStore(c.accounts.path), args.message_id, args.reason, lines.append):
        raise ValueError(f"no decision {args.message_id}")
    return {"settled": args.message_id, "reason": args.reason, "log": lines}
