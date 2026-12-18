import re
from dataclasses import dataclass

PERSON_ONLY = re.compile(r"\boperator\s+(?:sign-in|live\s+run|production\s+release|preview)\b", re.IGNORECASE)


@dataclass(frozen=True)
class Question:
    id: str
    asked_at: float
    text: str = ""


@dataclass(frozen=True)
class Waiting:
    lease: object
    questions: tuple = ()
    operator_wait: str | None = None
    since: float | None = None
    other_wait: bool = False


@dataclass(frozen=True)
class Wake:
    issue: int
    key: str
    questions: tuple
    wait: str | None


def _span(minutes):
    return f"{minutes} minute" if minutes == 1 else f"{minutes} minutes"


def wake_text(minutes):
    return (f"No answer arrived in {_span(minutes)}. Proceed on your own recommendation and record the decision and "
            "its reason in progress.md. Run fleet track to set your card's step to the work you resume. Ask again "
            "only for a sign-in, a live run on real data, a production release or a preview a person must look at, "
            "and name it in the question or the wait as operator sign-in, operator live run, operator production "
            "release or operator preview.")


def settle_reason(minutes):
    return f"no answer in {_span(minutes)}; the coder proceeds on its own recommendation"


def clocked(lease, reason):
    return (lease.harness or {}).get("wait_clock") == {"park": lease.park_id, "reason": reason}


def wait_wake(waiting, now, minutes):
    lease, wait = waiting.lease, waiting.operator_wait
    if not minutes or lease.exited or waiting.other_wait:
        return None
    if any(PERSON_ONLY.search(text) for text in (wait or "", *(question.text for question in waiting.questions))):
        return None
    limit = minutes * 60
    overdue = sorted((question for question in waiting.questions if now - question.asked_at >= limit),
                     key=lambda question: (question.asked_at, question.id))
    if overdue:
        return Wake(lease.issue, f"question:{overdue[0].id}", tuple(question.id for question in overdue), wait)
    if waiting.questions or wait is None or waiting.since is None or lease.wake or clocked(lease, wait):
        return None
    return Wake(lease.issue, f"step:{lease.park_id}", (), wait) if now - waiting.since >= limit else None
