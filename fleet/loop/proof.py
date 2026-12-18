import re

from fleet.loop.escalation import trusted

COMMIT = re.compile(r"\b[0-9a-f]{10,40}\b")


def heading(name):
    words = "[ -]+".join(re.escape(word) for word in re.split(r"[ -]+", name.strip()))
    return re.compile(rf"Evidence:\s*(?i:{words})(?![\w-])")


def posted(comments, name, sha, same_tree):
    pattern = heading(name)
    return any(pattern.match(row["body"].lstrip().lstrip("#").lstrip()) and any(
        sha.startswith(token) or same_tree(token) for token in COMMIT.findall(row["body"]))
        for row in trusted(comments))
