from fleet.loop.decide import HOLD_STATE
from fleet.store import open_project

from .state import APIError

OWNER_FIELDS = {"role", "dispatch", "terminal"}
CLAIM = "claim "


def card_arguments(body):
    field, value = body.get("field"), body.get("value")
    if field == "stage" and isinstance(value, str) and value.casefold() == HOLD_STATE.casefold():
        value = HOLD_STATE
    extra = body.keys() - {"field", "value"}
    question, owner, release = body.get("question"), body.get("owner"), body.get("release")
    if extra - {"question", "owner", "release"} or len(extra) > 1:
        raise APIError(400, "Expected a card field and a text value or null")
    if "question" in extra and not (field == "stage" and value == HOLD_STATE and _text(question)):
        raise APIError(400, f"Expected a question id with a {HOLD_STATE} stage")
    if "owner" in extra and not (field in {"stage", "step"} and isinstance(owner, dict) and owner.keys() == OWNER_FIELDS
                                 and all(_text(item) for item in owner.values()) and value != HOLD_STATE):
        raise APIError(400, "Expected the writing session's role, dispatch and terminal with a stage or step")
    if "release" in extra and not _text(release):
        raise APIError(400, "Expected a release operation id")
    return field, value, question, owner, release


def write_field(tracking, repo, number, field, value, *, question=None, owner=None, release=None):
    database = tracking.project(repo).database

    def store():
        return open_project(database)

    if question is not None:
        return _hold_write(tracking, store, repo, number, value, lambda: _begin_link(tracking, store, number, question))
    if field == "stage" and value == HOLD_STATE and owner is None and release is None:
        return _hold_write(tracking, store, repo, number, value, lambda: _begin_operator_hold(store, number))
    if owner is not None:
        resumed = {}
        return tracking.write_card(repo, number, field, value,
                                   before=lambda card: resumed.update(_resumable(store, number, owner, card)),
                                   after=lambda: _landed(store, number, field, value, resumed.get("op"), owner))
    if release is not None:
        try:
            return tracking.write_card(repo, number, field, value,
                                       before=lambda card: _unclaimed(store, number, release, card))
        except Claimed:
            return {"claimed": True}
    return tracking.write_card(repo, number, field, value)


class Claimed(Exception):
    pass


def _hold_write(tracking, store, repo, number, value, begin):
    pending = {}

    def before(card):
        pending["op"] = begin()
        return lambda: settle(False)

    def settle(landed):
        with store() as current:
            current.settle_hold(number, pending["op"], landed)

    return tracking.write_card(repo, number, "stage", value, before=before, after=lambda: settle(True))


def _begin_link(tracking, store, number, question):
    with store() as current:
        for candidate in _question_ids(tracking, question):
            op = current.begin_link(number, candidate)
            if op is not None:
                return op
    raise APIError(404, f"No open question {question} on issue {number}")


def _begin_operator_hold(store, number):
    with store() as current:
        return current.begin_operator_hold(number)


def _resumable(store, number, owner, card):
    with store() as current:
        hold = current.hold(number)
        state = current.hold_state(number, owner["role"], dispatch=owner["dispatch"], terminal=owner["terminal"])
    if state is None:
        if ((card.get("stage") or {}).get("name") or "").casefold() == HOLD_STATE.casefold():
            raise APIError(409, f"The card's {HOLD_STATE} is an operator hold; only the orchestrator clears it")
        return {}
    if state == "operator":
        raise APIError(409, f"The card's {HOLD_STATE} is an operator hold; only the orchestrator clears it")
    if state == "unsettled":
        raise APIError(409, f"The card's {HOLD_STATE} hold has an unsettled write; the orchestrator must repeat it")
    if state == "held":
        raise APIError(409, f"The card's {HOLD_STATE} waits on question {hold['question']}, still open or not this session's")
    return {"op": hold["op"]}


def _landed(store, number, field, value, op, owner):
    _resume(store, number, field, op, owner)
    if field == "step" and value is not None:
        with store() as current:
            current.note_step(number, owner["role"], owner["dispatch"], owner["terminal"], value)


def _resume(store, number, field, op, owner):
    if op is None:
        return
    session = {"dispatch": owner["dispatch"], "terminal": owner["terminal"]}
    with store() as current:
        if field == "stage":
            current.restore_hold(number, op, **session)
        else:
            current.retire_hold(number, op, role=owner["role"], **session)


def _unclaimed(store, number, release, card):
    with store() as current:
        operation = current.release_receipt(release)
        leases = [lease for lease in current.list_leases() if lease.issue == number]
    if operation is None or operation["finished"] or operation["issue"] != number:
        raise APIError(409, f"Release {release} is not an unfinished release of issue {number}")
    originals = {(target["role"], target["session"]["dispatch"], target["session"]["terminal"])
                 for target in operation["targets"]}
    agent = (card.get("agent") or {}).get("text") or ""
    if (agent.startswith(CLAIM) and agent != operation["claim"]
            or any((lease.role, lease.session.dispatch, lease.session.terminal) not in originals for lease in leases)):
        raise Claimed()


def _question_ids(tracking, question):
    forwarded = [] if tracking.decisions is None else [
        row.message_id for row in tracking.decisions.list_decisions() if row.forward_id == question]
    return [question, *forwarded]


def _text(value):
    return isinstance(value, str) and value.strip() and len(value) <= 1024 and "\x00" not in value
