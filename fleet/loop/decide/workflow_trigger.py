import re

INPUT = "fleet_batch"
KEY = re.compile(r"(?P<indent> *)(?P<quote>[\"']?)(?P<key>[A-Za-z0-9_-]+)(?P=quote):(?: (?P<rest>.*))?")
EXPRESSION = re.compile(r"\$\{\{\s*inputs\.fleet_batch\s*\}\}")
COMMENT = re.compile(r"(?:^|\s)#.*")


def dispatchable(found, name):
    return (isinstance(found, dict) and found.get("state") == "active"
            and found.get("path") == f".github/workflows/{name}" and isinstance(found.get("text"), str)
            and dispatch_ready(found["text"]))


def dispatch_ready(text):
    top = _mapping(_lines(text))
    if not top or "on" not in top or "run-name" not in top or not EXPRESSION.search(top["run-name"][0]):
        return False
    inputs = _child(_child(_child(top, "on"), "workflow_dispatch"), "inputs")
    if not inputs or INPUT not in inputs:
        return False
    for name in inputs:
        spec = _child(inputs, name)
        if spec is None:
            return False
        if name == INPUT and spec.get("type", ("string",))[0] != "string":
            return False
        if name != INPUT and spec.get("required", ("false",))[0] != "false" and "default" not in spec:
            return False
    return True


def _lines(text):
    if "\t" in text:
        return None
    lines = []
    for raw in text.splitlines():
        line = COMMENT.sub("", raw).rstrip()
        if line.startswith(("%", "...")):
            return None
        if line.strip() and line != "---":
            lines.append(line)
    return lines


def _child(mapping, key):
    if not mapping or key not in mapping:
        return None
    rest, block = mapping[key]
    return None if rest else _mapping(block)


def _mapping(lines):
    if lines is None:
        return None
    found = {}
    base = len(lines[0]) - len(lines[0].lstrip(" ")) if lines else 0
    start = 0
    while start < len(lines):
        match = KEY.fullmatch(lines[start])
        rest = (match["rest"] or "").strip() if match else ""
        if not match or len(match["indent"]) != base or match["key"] in found or rest.startswith(("&", "*", "!", "{")):
            return None
        end = start + 1
        while end < len(lines) and len(lines[end]) - len(lines[end].lstrip(" ")) > base:
            end += 1
        found[match["key"]] = rest, lines[start + 1:end]
        start = end
    return found
