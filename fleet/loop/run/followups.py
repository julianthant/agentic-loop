import re
from dataclasses import dataclass, replace

from fleet.post_signature import unsigned
from fleet.github.tickets import TicketRefused, owned_pathspecs, ref, ticket_fields
from fleet.loop.decide.approval import approvals
from fleet.loop.escalation import timestamp, trusted

PROTECTED = (".github/", "fleet.toml")
BRIEF = re.compile(r"^(Owned paths|Stop when|Gate):(.*)$")
GRANT = re.compile(r"^(Outcome|Owned paths):(.*)$")
GRANT_OPENING = "ruling: approved follow-up"
HEADER = re.compile(r"Ruling: approved follow-up for (\S+?)\.?")
UNCHANGED = re.compile(r"Ruling: follow-up for (\S+) unchanged\.?(?:\nResets: (?:CI|FIX) count)?")
WORK = (r"(?:(?:the|a|each|every|its|all)\s+)?"
        r"(?:(?:completed?|finished|final|last|full|whole|entire|approved|reviewed|pushed|merged|green|coder|task)\s+)*"
        r"(?:head|fix|fixes|changes?|scope|branch|work|batch|commits?|implementation|round|pull\s+request|PR)")
DONE = r"`?fleet\s+done\s+--pushed\b"
LOOP = r"to\s+(?:fleet|the\s+loop)"
HANDBACK = re.compile(rf"""\s*(?:
    (?:the\s+)?(?:(?:final|last|coder)\s+)*(?:(?:round|coder)\s+)?(?:
        push(?:es)?\s+{WORK}(?:[\s.]*$|\s+(?:and|after|with|for)\b)
        | hands?\s+(?:{WORK}|it)\s+(?:(?:over|back)\s+)?(?:{LOOP}\s+)?with\s+{DONE}
        | hands?\s+{WORK}\s+(?:(?:over|back)\s+)?{LOOP}(?:[\s.]*$|\s+for\s+(?:task\s+)?(?:CI|review|landing)\b))
    | (?:the\s+reviewer\s+(?:clears|approves)\s+(?:{WORK}|it)\s+and\s+(?:{WORK}|it)|{WORK})
        \s+(?:is|are)\s+(?:pushed|merged|landed|handed\s+(?:back|over))(?:[\s.]*$|\s+(?:and|with|after)\b))
    """, re.IGNORECASE | re.VERBOSE)
NARRATIVE = re.compile(r"\b(?:no|not|never|without|why|whether|how|what|when|which|that)\b", re.IGNORECASE)
READ_ONLY = "This ticket is a read-only investigation"
APPROVED_FIX = "This ticket is an investigation with one approved follow-up"


@dataclass(frozen=True)
class FollowUp:
    reason: str | None
    paths: tuple = ()
    text: str = ""
    source: str = ""
    granted_at: float = 0
    resumed_at: float = 0
    ended: tuple = ()

    @property
    def since(self):
        return max(self.granted_at, self.resumed_at)

    def in_force(self, at):
        windows = (*self.ended, (self, float("inf")))
        return next((grant for grant, end in windows if grant.since <= at < end), None)


def is_investigation(body):
    fields = ticket_fields(body, BRIEF)
    if not re.match(r"none\b", fields.get("Owned paths", [""])[0].strip("`"), re.IGNORECASE):
        return False
    stop = fields.get("Stop when", [""])[0]
    return bool(stop) and not any(hands_back(sentence) for sentence in re.split(r"[.;]\s", stop))


def hands_back(sentence):
    lead, *steps = re.split(r",?\s(?:and\s)?then\s", sentence)
    return bool(HANDBACK.match(lead)) or not NARRATIVE.search(lead) and any(HANDBACK.match(step) for step in steps)


def follow_up(repository, number, body, comments, pulls=(), protected=()):
    if not is_investigation(body):
        return None
    decision = granted = FollowUp("no follow-up grant is recorded on the issue")
    ended = []
    for at, row in ruling_events(comments):
        before = decision
        if at == changed_at(row) and row["body"].strip().lower().startswith(GRANT_OPENING):
            decision = granted = read_grant(repository, number, row, (*PROTECTED, *protected))
        elif continues(repository, number, row):
            if decision.reason:
                decision = granted if granted.reason else replace(granted, resumed_at=at)
        elif not decision.reason and not approves_head(row):
            decision = FollowUp(f"{named(row)} is newer than the grant, and no later "
                                f"`Ruling: follow-up for #{number} unchanged.` keeps it")
        if decision is not before and not before.reason:
            ended.append((before, at))
    if decision.reason:
        return decision
    if any(gate.strip("`").casefold() not in ("", "none") for gate in ticket_fields(body, BRIEF).get("Gate", ())):
        return FollowUp("the ticket's Gate needs its own decision, which a follow-up grant cannot give")
    if any(spends(pull, decision, repository) for pull in pulls):
        return FollowUp(f"{decision.source} was already used by a merged pull request")
    return replace(decision, ended=tuple(ended))


def rulings(comments):
    return sorted((row for row in trusted(comments) if row["body"].lstrip().startswith("Ruling:")), key=changed_at)


def ruling_events(comments):
    return sorted(((at, row) for row in rulings(comments)
                   for at in sorted({timestamp(row.get("created_at")), changed_at(row)})), key=lambda event: event[0])


def changed_at(row):
    return max(timestamp(row.get("created_at")), timestamp(row.get("updated_at")))


def named(row):
    return f"the ruling {row.get('html_url') or row.get('created_at')}"


def approves_head(row):
    return (changed_at(row) == timestamp(row.get("created_at")) and len(unsigned(row["body"]).strip().splitlines()) == 1
            and any(approvals([row])))


def continues(repository, number, row):
    match = UNCHANGED.fullmatch("\n".join(line.strip() for line in row["body"].strip().splitlines()))
    return bool(match) and changed_at(row) == timestamp(row.get("created_at")) and names(match[1], repository, number)


def names(target, repository, number):
    try:
        found = ref(target, repository)
    except TicketRefused:
        return False
    return (found[0].casefold(), found[1]) == (repository.casefold(), number)


def read_grant(repository, number, row, protected):
    text = row["body"].strip()
    posted, name = timestamp(row.get("created_at")), named(row)
    if not posted or changed_at(row) != posted:
        return FollowUp(f"{name} was edited after it was posted or has no posting time, so it needs a fresh grant")
    lines = [line for line in text.splitlines() if line.strip()]
    header = HEADER.fullmatch(lines[0].strip())
    if not header or not names(header[1], repository, number):
        return FollowUp(f"{name} does not name this ticket as `Ruling: approved follow-up for #{number}`")
    fields, paths = ticket_fields(text, GRANT), owned_pathspecs(text)
    if any(len(fields.get(label, ())) != 1 or not fields[label][0] for label in ("Outcome", "Owned paths")) or not paths or len(lines) != 3:
        return FollowUp(f"{name} needs one `Outcome:` line, one `Owned paths:` line listing exact paths and no other line")
    if blocked := [path for path in paths if any(overlaps(path, guarded) for guarded in protected)]:
        return FollowUp(f"{name} covers protected or unbounded paths ({', '.join(blocked)}), which need their own ticket")
    return FollowUp(None, tuple(paths), text, name, posted)


def overlaps(pathspec, guarded):
    left, right = literal_parts(pathspec), literal_parts(guarded)
    shared = min(len(left), len(right))
    return left[:shared] == right[:shared]


def literal_parts(pathspec):
    parts = []
    for part in pathspec.split("/"):
        if re.search(r"[*?\[]", part):
            break
        if part not in ("", "."):
            parts.append(part)
    return parts


def linked_pulls(row):
    pull = row.get("pull_request") or {}
    merged_at = {pull.get("number"): pull.get("merged_at")}
    return tuple({"number": link.get("number"), "state": link.get("state"), "merged_at": merged_at.get(link.get("number")),
                  "repository": (link.get("repository") or {}).get("nameWithOwner")}
                 for link in row.get("pull_requests") or ())


def spends(pull, grant, repository):
    if pull["state"] != "MERGED" or (pull["repository"] or repository).casefold() != repository.casefold():
        return False
    return not pull["merged_at"] or timestamp(pull["merged_at"]) >= grant.granted_at


def project_follow_up(project, info):
    if not is_investigation(info.body):
        return None
    from fleet.loop.run.metadata import configuration

    return follow_up(project.repository, info.issue, info.body, info.comments, info.pulls,
                     configuration(project).get("operator_approval_paths", []))


def is_read_only(project, info):
    decision = project_follow_up(project, info)
    return decision is not None and decision.reason is not None


def follow_up_brief(project, info, target):
    decision = project_follow_up(project, info)
    if decision is None:
        return None, []
    if decision.reason:
        return (f"Investigate {target} and send the findings to the orchestrator with fleet ask.",
                investigation_lines(decision))
    return f"Finish the approved follow-up for {target} and hand off the pushed head with fleet done.", grant_lines(decision)


def investigation_lines(decision):
    return [
        f"{READ_ONLY}: {decision.reason}. This overrides progress.md and the handoff. "
        "Edit no tracked file, commit nothing and push nothing.",
        "Post the diagnosis as one issue comment whose first line is `Evidence: diagnosis`. Give the cause, the proof "
        "and the full SHA of the base commit you read.",
        "Unless progress.md says they were sent since the latest ruling, send the findings once with `fleet ask --findings "
        "\"<evidence link, cause, and the smallest fix as an outcome and exact paths>\"`, then record that in progress.md.",
        "An answer alone does not authorize edits. Continue into a fix only when the issue carries a current "
        "`Ruling: approved follow-up for` this ticket, as docs/tickets.md in the Fleet repository describes. If the answer "
        "ends the investigation or moves the fix to another ticket, record it in progress.md and run "
        "fleet done --blocked \"Investigation complete: <answer>\".",
    ]


def grant_lines(decision):
    return [
        f"{APPROVED_FIX}, granted by {decision.source}. "
        "It is current even when progress.md is newer:",
        decision.text,
        "Before the first commit, post the diagnosis as one issue comment whose first line is `Evidence: diagnosis`, "
        "with the cause, the proof and the full SHA of the base commit you read. Do not edit it once the fix has begun. "
        "Skip this if it is already posted and the base has not changed the approved paths since that commit.",
        f"Then make that fix once. Change only {', '.join(decision.paths)}. "
        "Fleet checks every commit, so a later revert does not clear another path. Do not ask for a second approval of it. "
        "If progress.md shows the fix was started or pushed, continue that work instead of starting again.",
        "Use fleet ask for anything beyond the grant. It never covers CI or workflow changes, security, live writes, "
        "releases, gates or weaker checks, and the ticket's `Do not touch:` line still applies.",
    ]


def carries_authority(project, info, brief):
    decision = project_follow_up(project, info)
    if decision is None:
        return not any(line.startswith((READ_ONLY, APPROVED_FIX)) for line in (brief or "").splitlines())
    return (READ_ONLY if decision.reason else "\n".join(grant_lines(decision))) in (brief or "")


def outdated_brief(project, info, saved):
    brief = saved.get("brief")
    return not carries_authority(project, info, brief) or (not brief and bool(saved.get("investigation")))


def findings_request(repository, number, comments):
    decided = rulings(comments)
    latest = decided[-1].get("id") or decided[-1].get("created_at") if decided else "none"
    return f"fleet:{repository.casefold()}#{number}:findings:{latest}"
