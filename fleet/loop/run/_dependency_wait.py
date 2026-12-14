import re

REPO = r"[\w.-]+/[\w.-]+"
LABEL = r"(?:issue|ticket)\s*:\s*"
ISSUE_REF = re.compile(rf"(?:{LABEL})?(?:https://github\.com/({REPO})/issues/|(?:({REPO})?#)?)"
                       r"([1-9]\d*)\b", re.IGNORECASE)
NEXT_REF = re.compile(r"\s*[,/]\s*(?:and\s+)?|\s+and\s+|\s+", re.IGNORECASE)
UNREAD_REF = re.compile(r"[\d#]|://|\b(?:issue|ticket)\s*:", re.IGNORECASE)
CLAUSE_END = re.compile(r"\.(?=\s|$)|\s+[-—]\s+|\s*[;,](?!\s*(?:and\s+)?https?://)", re.IGNORECASE)
ENTRY_END = re.compile(rf"{CLAUSE_END.pattern}|\s*$|(?:{NEXT_REF.pattern})(?={ISSUE_REF.pattern})", re.IGNORECASE)
EXPLICIT_START = rf"{LABEL}|https://github\.com/{REPO}/issues/|(?:{REPO})?#(?=\d)"
DEPENDENCY_WAIT = re.compile(rf"^Waiting on:\s*(?={EXPLICIT_START})", re.IGNORECASE)
PROSE_REF = re.compile(rf"(?<![\w/.-])(?={EXPLICIT_START})(?:{ISSUE_REF.pattern}(?:#issuecomment-\d+)?|{EXPLICIT_START})",
                       re.IGNORECASE)
BARE_CLAUSE = re.compile(rf"(?:{CLAUSE_END.pattern})\s*(?:(?:and|also|then|plus)\s+)*\d", re.IGNORECASE)
PERSON_WAIT = re.compile(r"\b(?:operator|orchestrator)\b", re.IGNORECASE)
PERSON_STEP = re.compile(
    r"^Waiting on:\s*(?:operator|orchestrator|approval|approved?|approves|ruling|permission|"
    r"please\s+decide|decide\s+(?:whether|if|which|how|what|when|who|where|between|on))\b", re.IGNORECASE,
)


def ref_key(match, repository):
    return (match[1] or match[2] or repository).casefold(), int(match[3])


def blockers(state):
    return dependency_refs(state.blocked or "", state.repository, state.issue) if state.state == "coding" else frozenset()


def ref_names(repository, refs):
    return ", ".join(f"#{number}" if repo == repository.casefold() else f"{repo}#{number}" for repo, number in sorted(refs))


def wait_step(repository, refs):
    return "Waiting for " + ref_names(repository, refs)


def dependency_refs(reason, repository, issue=None):
    reason = reason.replace("`", " ")
    if not (prefix := DEPENDENCY_WAIT.match(reason)):
        return frozenset()
    detail = reason[prefix.end():]
    refs = set()
    while match := ISSUE_REF.match(detail):
        refs.add(ref_key(match, repository))
        tail = detail[match.end():]
        if (separator := NEXT_REF.match(tail)) and (next_ref := ISSUE_REF.match(tail, separator.end())):
            if "," in separator[0] and next_ref[0].isdigit() and not ENTRY_END.match(tail, next_ref.end()):
                return frozenset()
            detail = tail[separator.end():]
            continue
        known = refs | {(repository.casefold(), issue)}
        for ref in PROSE_REF.finditer(tail):
            if not ref[3] or ref_key(ref, repository) not in known:
                return frozenset()
        first_clause = CLAUSE_END.split(tail, maxsplit=1)[0]
        if PERSON_WAIT.search(tail) or BARE_CLAUSE.search(tail) or UNREAD_REF.search(PROSE_REF.sub(" ", first_clause)):
            return frozenset()
        return frozenset(refs)
    return frozenset()


def other_blockers(state, ticket, evidence):
    closed = {ref for ref in blockers(state) if evidence.get(ref) == "closed"}
    return {((repo or state.repository).casefold(), number) for repo, number in ticket.blocker_refs} - closed


def stale_wait(state, evidence, ticket, leased):
    refs = blockers(state)
    if not (leased and refs) or other_blockers(state, ticket, evidence) or any(evidence.get(ref) != "closed" for ref in refs):
        return []
    closed = ", ".join(f"{repository}#{number}" for repository, number in sorted(refs))
    return [{"repository": state.repository, "issue": state.issue, "tier": state.tier, "at": state.updated_at,
             "condition": "stale-wait", "reason": f"the round waits on {closed}, which has closed"}]
