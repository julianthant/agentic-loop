import re
from collections import defaultdict

from fleet.github.tickets import ticket_fields
from fleet.loop.decide import HOLD_LABELS, HOLD_STATE, TICKET_TYPES
from fleet.store.authors import COMMIT

BATCH = "fleet:batch:"
TYPES = {"feat", "fix", "refactor", "test", "chore"}
TITLE = re.compile(r"^\[([^\]]+)\]\s+(.+)$")


def slug(text):
    return re.sub("[^a-z0-9]+", "-", text.lower()).strip("-")[:60].rstrip("-")


def labels(row):
    return {label["name"].casefold() for label in row.get("labels") or []}


def split_title(row):
    title = " ".join((row.get("title") or "").split()).removesuffix(f" (#{row['number']})")
    match = TITLE.fullmatch(title)
    return match.groups() if match else ("", title)


def naming(row, fallback):
    area, title = split_title(row)
    kind = "fix" if (row.get("type") or {}).get("name") == "Bug" else "feat"
    kinds = labels(row) & TYPES
    if len(kinds) == 1:
        kind = next(iter(kinds))
    scope = slug(area) or fallback
    description = title[:1].lower() + title[1:]
    return kind, slug(title), f"{kind}({scope}): {description} (#{row['number']})"


def proposal(repo, parent, members, batch):
    ids = [row["number"] for row in members]
    grouped = len(ids) > 1
    target = parent if grouped else members[0]
    scope = (slug(split_title(parent)[0]) if parent else "") or slug(repo.split("/")[-1]) or "project"
    kind, short, title = naming(target, scope)
    numbers = ([parent["number"]] if grouped else []) + ids
    prefix = "-".join(map(str, numbers))
    branch = f"{kind}/{prefix}-{batch if grouped else short or scope}"
    summary = batch.replace("-", " ").capitalize() if grouped else f"Addresses #{ids[0]}"
    if parent:
        summary += f" under #{parent['number']}"
    summary += "."
    closes = "\n".join(f"Closes #{number}" for number in ids)
    return {"issues": ids, "batch_label": BATCH + batch if batch else None, "branch": branch, "pr_title": title,
            "pr_body": f"## Summary\n{summary}\n\n## Resolved Issues\n{closes}",
            "commits": [naming(row, scope)[2] for row in members]}


def local(repo, ref):
    return (ref.get("repository") or {}).get("nameWithOwner", repo).casefold() == repo.casefold()


def reference(repo, ref):
    prefix = "" if local(repo, ref) else ref["repository"]["nameWithOwner"]
    return f"{prefix}#{ref['number']}"


def tracking_kind(row):
    kind = (row.get("type") or {}).get("name")
    if (row.get("contract") or {}).get("record") == "coordination":
        return "coordination"
    if kind == "Feature":
        return "feature"
    return "parent" if not kind and row.get("sub_issues") else None


def standalone(row):
    return ("parent" in row and row["parent"] is None and row.get("sub_issues") == []
            and (row.get("type") or {}).get("name") in TICKET_TYPES)


def card_status(row):
    resolved = row.get("resolved_wait")
    if resolved:
        return "Held" if resolved["remaining"] else "Todo"
    return ((row.get("card") or {}).get("status") or {}).get("name")


def placement(repo, row, by_number, children):
    link = row.get("parent")
    if standalone(row):
        if batch_name(row)[0]:
            return None, "A batch needs siblings under a shared feature."
        if any(item["field"] == "Standalone" for item in (row.get("contract") or {}).get("findings", [])):
            return None, "Check the standalone approval."
        return None, None
    if not link or not local(repo, link):
        return None, "Link an open feature in this project."
    parent = by_number.get(link["number"])
    if not parent or parent.get("state") != "open" or link.get("state") != "OPEN" or tracking_kind(parent) not in ("feature", "parent"):
        return None, f"Check the parent feature #{link['number']}."
    if (parent["number"], row["number"]) not in children:
        return None, f"Check both sides of the link to #{parent['number']}."
    return parent, None


def batch_name(row):
    keys = [name[len(BATCH):] for name in labels(row) if name.startswith(BATCH) or name == BATCH[:-1]]
    if not keys:
        return None, None
    if len(keys) != 1 or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", keys[0]):
        return None, "Use one fleet:batch: label with a kebab-case name."
    return keys[0], None


def resume_head(repo, row, pulls):
    pull = row.get("pull_request") or {}
    head, base = pull.get("head") or {}, pull.get("base") or {}
    branch = head.get("ref") or ""
    if (managed(row) or row.get("assignment") or not branch.startswith("task/")
            or ticket_fields(row.get("body")).get("Branch") not in ([branch], [f"`{branch}`"])
            or pull.get("state") != "open" or pull.get("draft") is not True or pull.get("merged_at")
            or pull.get("auto_merge") or pulls != {f"#{pull.get('number')}"}
            or not base.get("ref") or not COMMIT.fullmatch(head.get("sha") or "")
            or any(((side.get("repo") or {}).get("full_name") or "").casefold() != repo.casefold()
                   for side in (head, base))):
        return None
    return head["sha"]


def inspect_group(repo, parent, members, stale, problems):
    blockers, pulls = set(), set()
    active = held = False
    linked = set()
    if stale:
        problems.add("Refresh GitHub data before planning work.")
    milestone = (parent or members[0]).get("milestone") or {}
    if not milestone.get("number") or milestone.get("state") == "closed":
        problems.add("Assign an open milestone to the feature.")
    for row in ([parent] if parent else []) + members:
        number = row["number"]
        if row.get("milestone") and (row["milestone"].get("number") != milestone.get("number")
                                     or row["milestone"].get("state") == "closed"):
            problems.add(f"Check the milestone on #{number}.")
        if not split_title(row)[1]:
            problems.add(f"Add a short title to #{number}.")
        if len(labels(row) & TYPES) > 1:
            problems.add(f"Choose one change type for #{number}.")
        if row.get("blocked_by_stale") or row.get("blocked_by") is None:
            problems.add(f"Refresh dependencies for #{number}.")
        for ref in row.get("blocked_by") or []:
            if ref.get("state") != "CLOSED":
                blockers.add(reference(repo, ref))
        card = row.get("card") or {}
        if labels(row) & HOLD_LABELS or (card.get("stage") or {}).get("name") == HOLD_STATE:
            held = True
        if row is parent:
            continue
        status = card_status(row)
        if not status:
            problems.add(f"Check the project card for #{number}.")
        elif status != "Todo" or row.get("waiting") or (row.get("attention") or {}).get("state") in (
                "operator", "unknown", "stale", "orchestrator"):
            held = True
        if row.get("leases") or row.get("round"):
            active = True
        for ref in row.get("pull_requests") or []:
            if ref["state"] == "OPEN":
                pulls.add(reference(repo, ref))
                linked.add(number)
            elif ref["state"] == "MERGED":
                problems.add(f"Check the merged PR for open issue #{number}.")
    if len(pulls) > 1:
        problems.add("Resolve competing open pull requests.")
    if pulls and len(linked) != len(members):
        problems.add("The linked PR does not cover every issue in this ticket.")
    resume = resume_head(repo, members[0], pulls) if pulls and len(members) == 1 else None
    if resume:
        held |= any(name.startswith("wait:") for name in labels(members[0]))
    status = ("check" if problems else "active" if active or pulls and not resume else "blocked" if blockers
              else "held" if held else "ready")
    return {**({"resume_head": resume} if resume else {}),
            "feature": parent["number"] if parent else None, "milestone": milestone.get("number"),
            "status": status, "blockers": sorted(blockers), "pulls": sorted(pulls), "reasons": sorted(problems)}


def plan_tickets(repo, rows, *, stale=False):
    by_number = {row["number"]: row for row in rows if row.get("state") == "open"}
    children = {(row["number"], ref["number"]) for row in by_number.values() for ref in row.get("sub_issues") or []
                if local(repo, ref) and ref.get("state") == "OPEN"}
    groups, problems = defaultdict(list), defaultdict(set)
    for number in sorted(by_number):
        row = by_number[number]
        if tracking_kind(row):
            continue
        parent, problem = placement(repo, row, by_number, children)
        batch, invalid = batch_name(row)
        milestone = (row.get("milestone") or (parent or {}).get("milestone") or {}).get("number")
        key = (parent["number"] if parent else None, milestone, batch, None if parent and batch else number)
        groups[key].append(row)
        problems[key].update(error for error in (problem, invalid) if error)
    tickets, by_pull = [], defaultdict(list)
    for key, members in groups.items():
        feature_id, _, batch, _ = key
        parent = by_number.get(feature_id)
        ticket = proposal(repo, parent, members, batch)
        if len(ticket["branch"].split("/")[-1]) > 255:
            problems[key].add("Split this group to shorten the branch name.")
        ticket.update(inspect_group(repo, parent, members, stale, problems[key]))
        for pull in ticket["pulls"]:
            by_pull[pull].append(ticket)
        tickets.append(ticket)
    for pull, linked in by_pull.items():
        if len(linked) > 1:
            for ticket in linked:
                ticket["status"] = "check"
                ticket["reasons"].append(f"PR {pull} belongs to more than one ticket.")
    return tickets


def managed(row):
    batch, problem = batch_name(row)
    return bool(batch or problem or (row.get("parent") or standalone(row)) and not re.search(
        r"^Branch:[ \t]*`?(?:task|feasibility)/", row.get("body") or "", re.I | re.M))


def identity(ticket):
    return {key: ticket[key] for key in ("issues", "feature", "milestone", "batch_label", "branch",
                                        "pr_title", "pr_body", "commits")}
