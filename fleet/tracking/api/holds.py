"""Link a Needs you hold to the question it waits on, and clear it only when that question's asker resumes."""

from fleet.loop.decide import HOLD_STATE
from fleet.store import open_project

from .state import APIError

OWNER_FIELDS = {"role", "dispatch", "terminal"}


def card_arguments(body):
    field, value = body.get("field"), body.get("value")
    extra = body.keys() - {"field", "value"}
    question, owner = body.get("question"), body.get("owner")
    if extra - {"question", "owner"} or len(extra) > 1 or extra and field != "stage":
        raise APIError(400, "Expected a card field and a text value or null")
    if "question" in extra and not (value == HOLD_STATE and _text(question)):
        raise APIError(400, f"Expected a question id with a {HOLD_STATE} stage")
    if "owner" in extra and not (isinstance(owner, dict) and owner.keys() == OWNER_FIELDS
                                 and all(_text(item) for item in owner.values()) and value != HOLD_STATE):
        raise APIError(400, "Expected the writing session's role, dispatch and terminal")
    return field, value, question, owner


def write_stage(tracking, repo, number, value, *, question=None, owner=None):
    database = tracking.project(repo).database
    if question is not None:
        with open_project(database) as store:
            if all(store.link_hold(number, candidate) is None for candidate in _question_ids(tracking, question)):
                raise APIError(404, f"No open question {question} on issue {number}")
    elif value == HOLD_STATE:
        with open_project(database) as store:
            store.drop_hold(number)
    card = tracking.write_card(repo, number, "stage", value)
    if owner is not None:
        with open_project(database) as store:
            store.resume_hold(number, owner["role"], dispatch=owner["dispatch"], terminal=owner["terminal"])
    return card


def _question_ids(tracking, question):
    forwarded = [] if tracking.decisions is None else [
        row.message_id for row in tracking.decisions.list_decisions() if row.forward_id == question]
    return [question, *forwarded]


def _text(value):
    return isinstance(value, str) and value.strip() and len(value) <= 1024 and "\x00" not in value
