import re

_FENCE = re.compile(r"^[ \t]{0,3}(`{3,}|~{3,})(.*)$")
_ATX = re.compile(r"^[ \t]{0,3}#{1,6}[ \t]+(.+)$")
_SETEXT = re.compile(r"^[ \t]{0,3}(=+|-+)[ \t]*$")
_BARE_RULE = re.compile(r"=+|-+")


def heading_body(text):
    lines = text.strip().splitlines()
    span = _heading_span(lines)
    if span is None:
        return None
    start, end, title = span
    return title, "\n".join(lines[:start] + lines[end + 1:]).strip()


def _heading_span(lines):
    fence = None
    for index, line in enumerate(lines):
        if fence:
            if _closes(line, fence):
                fence = None
            continue
        if opener := _opener(line):
            fence = opener
            continue
        title = _atx_title(line)
        if title:
            return index, index, title
        if title == "":
            continue
        if text := _setext_title(lines, index):
            return index, index + 1, text
    return None


def _opener(line):
    match = _FENCE.match(line)
    if not match:
        return None
    marker, info = match.group(1), match.group(2)
    if marker[0] == "`" and "`" in info:
        return None
    return marker


def _closes(line, opener):
    match = _FENCE.match(line)
    if not match or match.group(2).strip():
        return False
    marker = match.group(1)
    return marker[0] == opener[0] and len(marker) >= len(opener)


def _atx_title(line):
    match = _ATX.match(line)
    if not match:
        return None
    return re.sub(r"[ \t]+#+$", "", match.group(1)).strip()


def _setext_title(lines, index):
    if index + 1 >= len(lines):
        return None
    rule = _SETEXT.match(lines[index + 1])
    if not rule or len(rule.group(1)) < 3:
        return None
    line = lines[index]
    if len(line) - len(line.lstrip(" \t")) >= 4:
        return None
    text = line.strip()
    if not text or _BARE_RULE.fullmatch(text):
        return None
    return text
