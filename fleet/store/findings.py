import re
from collections import Counter
from dataclasses import asdict, dataclass

AFTER_BLOCKERS = re.compile(r"(?mi)^\W*(?:non-blocking findings|post-merge checks)\W*:")
ITEM = re.compile(r"(?m)^\s*\d+[.)]\s+")
TAG = re.compile(r"Checkable:\s*(yes|no)\b(?:\s*\(([^)]*)\))?", re.IGNORECASE)
UNTAGGED = "untagged"
UNNAMED = "unnamed"


@dataclass(frozen=True)
class Blocker:
    issue: int
    sha: str
    tier: str
    recorded_at: float
    checkable: str
    check: str
    text: str


def blockers(findings):
    after = AFTER_BLOCKERS.search(findings)
    listed = findings[:after.start()] if after else findings
    return [_tagged(item) for item in ITEM.split(listed)[1:] or [listed]]


def _tagged(item):
    tags = list(TAG.finditer(item))
    if not tags:
        return UNTAGGED, "", " ".join(item.split())
    tag = tags[-1]
    text = " ".join((item[:tag.start()] + item[tag.end():]).split())
    if tag[1].lower() == "no":
        return "no", "", text
    return "yes", (tag[2] or "").split(":")[0].strip().lower() or UNNAMED, text


def fix_blockers(store, repo, since):
    rows = store._connection.execute(
        "SELECT issue, sha, tier, recorded_at, findings FROM verdicts "
        "WHERE repository = ? AND verdict = 'FIX' AND recorded_at >= ? ORDER BY recorded_at, issue, sha",
        (repo, since)).fetchall()
    return [Blocker(row["issue"], row["sha"], row["tier"], row["recorded_at"], *parts)
            for row in rows for parts in blockers(row["findings"])]


def check_counts(found):
    counts = Counter(blocker.check if blocker.checkable == "yes" else blocker.checkable for blocker in found)
    return dict(sorted(counts.items(), key=lambda entry: (-entry[1], entry[0])))


def listing(found, width=None):
    return [asdict(blocker) | {"sha": blocker.sha[:7], "text": blocker.text if width is None else blocker.text[:width]}
            for blocker in found]
