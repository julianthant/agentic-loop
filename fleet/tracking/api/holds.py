"""Link a Needs you hold to the question it waits on, and clear it only when that question's asker resumes."""

from fleet.loop.decide import HOLD_STATE
from fleet.store import open_project

from .state import APIError

OWNER_FIELDS = {"role", "dispatch", "terminal"}
CLAIM = "claim "


def card_arguments(body):
    field, value = body.get("field"), body.get("value")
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
        return tracking.write_card(repo, number, field, value, before=lambda card: _link(tracking, store, number, question))
    if owner is not None:
        resumed = {}
        return tracking.write_card(repo, number, field, value,
                                   before=lambda card: resumed.update(_resumable(store, number, owner, card)),
                                   after=lambda: _resume(store, number, field, resumed.get("question")))
    if release is not None:
        try:
            return tracking.write_card(repo, number, field, value,
                                       before=lambda card: _unclaimed(store, number, release, card))
        except Claimed:
            return {"claimed": True}
    if field == "stage" and value == HOLD_STATE:
        def drop():
            with store() as current:
                current.drop_hold(number)
        return tracking.write_card(repo, number, field, value, after=drop)
    return tracking.write_card(repo, number, field, value)


class Claimed(Exception):
    pass


def _link(tracking, store, number, question):
    with store() as current:
        previous = current.hold(number)
        if all(current.link_hold(number, candidate) is None for candidate in _question_ids(tracking, question)):
            raise APIError(404, f"No open question {question} on issue {number}")

    def undo():
        with store() as current:
            current.put_hold(number, previous)
    return undo


def _resumable(store, number, owner, card):
    with store() as current:
        hold = current.hold(number)
        resolved = current.hold_resolved_for(number, owner["role"], dispatch=owner["dispatch"],
                                             terminal=owner["terminal"])
    if hold is None:
        if ((card.get("stage") or {}).get("name") or "").casefold() == HOLD_STATE.casefold():
            raise APIError(409, f"The card's {HOLD_STATE} is an operator hold; only the orchestrator clears it")
        return {}
    if not resolved:
        raise APIError(409, f"The card's {HOLD_STATE} waits on question {hold['question']}, still open or not this session's")
    return {"question": hold["question"]}


def _resume(store, number, field, question):
    if question is None:
        return
    with store() as current:
        if field == "stage":
            current.restore_hold(number, question)
        else:
            current.retire_hold(number, question)


def _unclaimed(store, number, release, card):
    with store() as current:
        operation = current.release_operation(number)
        leases = [lease for lease in current.list_leases() if lease.issue == number]
    if operation is None or operation["id"] != release:
        raise APIError(409, f"Release {release} is not the unfinished release of issue {number}")
    originals = {(target["role"], target["session"]["dispatch"], target["session"]["terminal"])
                 for target in operation["targets"]}
    if (((card.get("agent") or {}).get("text") or "").startswith(CLAIM)
            or any((lease.role, lease.session.dispatch, lease.session.terminal) not in originals for lease in leases)):
        raise Claimed()


def _question_ids(tracking, question):
    forwarded = [] if tracking.decisions is None else [
        row.message_id for row in tracking.decisions.list_decisions() if row.forward_id == question]
    return [question, *forwarded]


def _text(value):
    return isinstance(value, str) and value.strip() and len(value) <= 1024 and "\x00" not in value
