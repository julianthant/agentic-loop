import re
from dataclasses import dataclass

from fleet.github.tickets import TicketRefused, owned_pathspecs, ref, ticket_fields
from fleet.loop.decide.approval import approvals
from fleet.loop.escalation import timestamp, trusted

PROTECTED = (".github/", "fleet.toml")
BRIEF = re.compile(r"^(Owned paths|Stop when|Gate):(.*)$")
GRANT = re.compile(r"^(Outcome|Owned paths):(.*)$")
GRANT_OPENING = "ruling: approved follow-up"
HEADER = re.compile(r"Ruling: approved follow-up for (\S+?)\.?")
UNCHANGED = "Follow-up: unchanged"
HANDBACK = re.compile(r"--pushed|\b(?:merged|landed|lands|pushed|pushes)\b", re.IGNORECASE)
NEGATED = re.compile(r"\b(?:no|not|never|without)\b", re.IGNORECASE)


@dataclass(frozen=True)
class FollowUp:
    reason: str | None
    paths: tuple = ()
    text: str = ""
    url: str | None = None
    granted_at: float = 0


def is_investigation(body):
    fields = ticket_fields(body, BRIEF)
    if not re.match(r"none\b", fields.get("Owned paths", [""])[0].strip("`"), re.IGNORECASE):
        return False
    stop = fields.get("Stop when", [""])[0]
    return bool(stop) and not any(HANDBACK.search(clause) and not NEGATED.search(clause)
                                  for clause in re.split(r"[.;,]\s", stop))


def follow_up(repository, number, body, comments, pulls=(), protected=()):
    if not is_investigation(body):
        return None
    decision = FollowUp("no follow-up grant is recorded on the issue")
    for row in rulings(comments):
        if row["body"].strip().lower().startswith(GRANT_OPENING):
            decision = read_grant(repository, number, row, (*PROTECTED, *protected))
        elif not decision.reason and not leaves_grant(row):
            decision = FollowUp(f"{named(row)} is newer than the grant and does not say `{UNCHANGED}`")
    if decision.reason:
        return decision
    if any(gate.strip("`").casefold() not in ("", "none") for gate in ticket_fields(body, BRIEF).get("Gate", ())):
        return FollowUp("the ticket's Gate needs its own decision, which a follow-up grant cannot give")
    if any(spends(pull, decision, repository) for pull in pulls):
        return FollowUp(f"the grant {decision.url or ''} was already used by a merged pull request")
    return decision


def rulings(comments):
    return sorted((row for row in trusted(comments) if row["body"].lstrip().startswith("Ruling:")), key=changed_at)


def changed_at(row):
    return max(timestamp(row.get("created_at")), timestamp(row.get("updated_at")))


def named(row):
    return f"the ruling {row.get('html_url') or row.get('created_at')}"


def leaves_grant(row):
    lines = [line.strip() for line in row["body"].strip().splitlines()]
    return UNCHANGED in lines[1:] or len(lines) == 1 and any(approvals([row]))


def read_grant(repository, number, row, protected):
    text = row["body"].strip()
    posted, name = timestamp(row.get("created_at")), named(row)
    if not posted or changed_at(row) != posted:
        return FollowUp(f"{name} was edited after it was posted or has no posting time, so it needs a fresh grant")
    header = HEADER.fullmatch(text.splitlines()[0].strip())
    try:
        target = ref(header[1], repository) if header else None
    except TicketRefused:
        target = None
    if target is None or (target[0].casefold(), target[1]) != (repository.casefold(), number):
        return FollowUp(f"{name} does not name this ticket as `Ruling: approved follow-up for #{number}`")
    fields, paths = ticket_fields(text, GRANT), owned_pathspecs(text)
    if any(len(fields.get(label, ())) != 1 or not fields[label][0] for label in ("Outcome", "Owned paths")) or not paths:
        return FollowUp(f"{name} needs one `Outcome:` line and one `Owned paths:` line listing exact paths")
    if blocked := [path for path in paths if any(overlaps(path, guarded) for guarded in protected)]:
        return FollowUp(f"{name} covers protected or unbounded paths ({', '.join(blocked)}), which need their own ticket")
    return FollowUp(None, tuple(paths), text, row.get("html_url"), posted)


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


def investigation_lines(decision):
    return [
        f"This ticket is a read-only investigation: {decision.reason}. This overrides progress.md and the handoff. "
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
        f"This ticket is an investigation with one approved follow-up, granted at {decision.url}. "
        "It is current even when progress.md is newer:",
        decision.text,
        "Before the first commit, post the diagnosis as one issue comment whose first line is `Evidence: diagnosis`, "
        "with the cause, the proof and the full SHA of the base commit you read. Skip this if it is already posted.",
        f"Then make that fix once. Change only {', '.join(decision.paths)}. Do not ask for a second approval of it. "
        "If progress.md shows the fix was started or pushed, continue that work instead of starting again.",
        "Use fleet ask for anything beyond the grant. It never covers CI or workflow changes, security, live writes, "
        "releases, gates or weaker checks, and the ticket's `Do not touch:` line still applies.",
    ]


def findings_request(repository, number, comments):
    decided = rulings(comments)
    latest = decided[-1].get("id") or decided[-1].get("created_at") if decided else "none"
    return f"fleet:{repository.casefold()}#{number}:findings:{latest}"
