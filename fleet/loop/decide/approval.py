import re

from fleet.loop.escalation import trusted

WAIT = "waiting: operator approval"
APPROVED = re.compile(
    r"(?:operator |workflow diff |CI diff )?approved(?: at| for| on)? (?:head |commit )?([0-9a-f]{7,40})[.]?",
    re.IGNORECASE,
)


def approvals(comments):
    for comment in trusted(comments):
        first = comment["body"].splitlines()[0]
        if first.startswith("Ruling:"):
            text = first.removeprefix("Ruling:").strip().replace("**", "").replace("`", "")
            if match := APPROVED.fullmatch(text):
                yield match[1].lower()
