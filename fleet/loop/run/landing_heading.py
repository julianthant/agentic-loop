import re

_FENCE = re.compile(r"^([ \t]{0,3}(?:(?:[-+*]|\d{1,9}[.)])[ \t]+)*)(`{3,}|~{3,})(.*)$")
_ATX = re.compile(r"^[ \t]{0,3}#{1,6}[ \t]+(.+)$")
_SETEXT = re.compile(r"^[ \t]{0,3}(=+|-+)[ \t]*$")
_RAW_HTML = re.compile(r"<(pre|script|style|textarea)(?=[\s>]|$)", re.IGNORECASE)
_HTML_TAG = re.compile(r"</?[A-Za-z][A-Za-z0-9-]*(?=[\s/>]|$)")
_CODE_SPAN = re.compile(r"(`+).*?\1")
_OTHER_BLOCK = re.compile(
    r"[ \t>#<|]|[-+*](?:[ \t]|$)|\d{1,9}[.)](?:[ \t]|$)|\[[^\]]*\]:|([-_*=])(?:[ \t]*\1)*[ \t]*$")


def heading_body(text):
    lines = text.strip().splitlines()
    span = _heading_span(lines)
    if span is None:
        return None
    start, end, title = span
    return title, "\n".join(lines[:start] + lines[end + 1:]).strip()


def _heading_span(lines):
    fence = html_end = None
    for index, line in enumerate(lines):
        if fence:
            if _closes(line, fence):
                fence = None
            continue
        if html_end is not None:
            html_end = _html_end_after(line, html_end)
            continue
        if fence := _opener(line):
            continue
        if (opened := _html_start(line)) is not None:
            html_end = _html_end_after(line, opened)
            continue
        title = _atx_title(line)
        if title:
            return index, index, title
        if title is None and (setext := _setext_title(lines, index)):
            return index, index + 1, setext
        if _leaves_comment_open(line):
            html_end = "-->"
    return None


def _opener(line):
    match = _FENCE.match(line)
    if not match:
        return None
    lead, marker, info = match.groups()
    if marker[0] == "`" and "`" in info:
        return None
    return marker, len(lead) + 3 if lead.strip() else 3


def _closes(line, fence):
    opener, indent = fence
    marker = line.strip()
    return (len(line) - len(line.lstrip(" \t")) <= indent
            and len(marker) >= len(opener) and marker == opener[0] * len(marker))


def _html_start(line):
    text = line.lstrip()
    if text.startswith("<!--"):
        return "-->"
    if raw := _RAW_HTML.match(text):
        return f"</{raw.group(1).lower()}>"
    return "" if _HTML_TAG.match(text) else None


def _html_end_after(line, end):
    if end == "-->":
        closed = "-->" in line and line.rfind("<!--") <= line.rfind("-->")
        return None if closed else end
    if end:
        return None if end in line.lower() else end
    if _leaves_comment_open(line):
        return "-->"
    return end if line.strip() else None


def _leaves_comment_open(line):
    visible = _CODE_SPAN.sub("", line)
    return visible.rfind("<!--") > visible.rfind("-->")


def _atx_title(line):
    match = _ATX.match(line)
    if not match:
        return None
    return re.sub(r"[ \t]+#+$", "", match.group(1)).strip()


def _setext_title(lines, index):
    if index + 1 >= len(lines) or index and lines[index - 1].strip():
        return None
    rule = _SETEXT.match(lines[index + 1])
    if not rule or len(rule.group(1)) < 3:
        return None
    line = lines[index]
    if not line.strip() or _OTHER_BLOCK.match(line):
        return None
    return line.strip()
