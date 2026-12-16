import re

from fleet.loop.decide import HOLD_LABELS
from fleet.loop.escalation import trusted

BATCH = re.compile(r"\bbatch(?:ed)?(?:\s+(?:ticket|into|in|by|under|with))*\s*:?\s*(?:\(\s*)?#([1-9][0-9]{0,9})\b",
                   re.IGNORECASE)


def labelled_later(row):
    return any(label.get("name") in HOLD_LABELS for label in row.get("labels") or ())


def named_batch(text):
    match = BATCH.search(text or "")
    return int(match[1]) if match else None


def batch_of(row, comments):
    if not labelled_later(row):
        return None
    rulings = [named_batch(comment["body"]) for comment in trusted(comments)
               if comment["body"].lstrip().startswith("Ruling:")]
    return next((number for number in reversed(rulings) if number), named_batch(row.get("body")))
