import re
from collections import Counter

from fleet.config.machine import tier_routes
from fleet.github.tickets import (
    OPTIONAL, REQUIRED, TicketRefused, branch_name, check_branch, owned_pathspecs, ticket_fields, ticket_refs, tier_kind_lines,
)
from fleet.loop.decide import HOLD_LABELS, HOLD_STATE, TICKET_TYPES
from fleet.loop.escalation import TRUSTED

COMMON = ("Summary", "Outcome", "Milestone")
WORKER = (*COMMON, *(label for label in REQUIRED if label not in COMMON), "Gate", "Acceptance")
LISTS = {"Summary": "one to three bullets", "Acceptance": "at least one item"}
LABEL = re.compile(rf"^({'|'.join((*WORKER, *OPTIONAL, 'Record', 'Standalone'))}):(.*)$")
APPROVED = re.compile(r"approved\b.*\w", re.IGNORECASE)
ITEM = re.compile(r"\s*(?:[-*+]|[0-9]{1,9}[.)])\s+(?:\[[ xX]\]\s*)?(\S.*)")
EMPTY_ITEM = re.compile(r"\[[ xX]\]")
WORK_RECORDS = ("task", "bug", "standalone")


def listed_items(body, heading):
    items, inside = [], False
    for line in (body or "").splitlines():
        if not inside:
            inside = line.strip() == heading
        elif not line.strip():
            continue
        elif match := ITEM.match(line):
            items.append(match[1].strip())
        elif items and line[:1].isspace():
            items[-1] += " " + line.strip()
        else:
            break
    return items


def acceptance_items(body):
    return listed_items(body, "Acceptance:")


def authored_items(body, heading):
    items = listed_items(body, heading)
    return [item for item in items if not EMPTY_ITEM.fullmatch(item)], len(items)


def route_problems(body, tiers):
    found, unread = tier_kind_lines(body)
    for line in unread:
        field = "Tier" if re.match(r"\s*tier", line, re.IGNORECASE) else "Kind"
        yield field, "invalid", f"{line!r} is not an exact 'Tier: ' or 'Kind: ' line"
    for label, values in found.items():
        if len(values) > 1:
            yield label, "repeated", f"'{label}:' occurs {len(values)} times: {', '.join(map(repr, values))}"
    for tier in found["Tier"]:
        if tiers is not None and tier not in tiers:
            yield "Tier", "invalid", f"'Tier:' {tier!r} is not a configured tier ({', '.join(sorted(tiers))})"
    for kind in found["Kind"]:
        if kind not in ("backend", "ui"):
            yield "Kind", "invalid", f"'Kind:' {kind!r} is not backend or ui"
    if tiers is not None and found["Kind"] == ["ui"] and len(found["Tier"]) == 1 and found["Tier"][0] in tiers:
        tier = found["Tier"][0]
        if not tier_routes(tiers, tier, "ui"):
            able = [name for name in sorted(tiers) if name != "top" and tier_routes(tiers, name, "ui")]
            yield "Kind", "invalid", (f"'Kind: ui' needs a Claude route and tier {tier!r} has none; "
                                      f"tiers with one: {', '.join(able) or 'none'}")


def check_tier_and_kind(text, tiers):
    for _, _, message in route_problems(text, tiers):
        raise TicketRefused(message)
    found, _ = tier_kind_lines(text)
    return tuple(f"{key.lower()}:{value}" for key, values in found.items() for value in values)


def record_kind(row, fields):
    kind = (row.get("type") or {}).get("name")
    if fields.get("Record") == ["coordination"]:
        return "coordination"
    if kind == "Feature":
        return "feature"
    if kind not in TICKET_TYPES:
        return "unclassified"
    approved = [APPROVED.match(value) for value in fields.get("Standalone", ())]
    if row.get("parent") is None and approved and all(approved) and row.get("author_association") in TRUSTED:
        return "standalone"
    return kind.casefold()


def ref_name(ref):
    return f"{ref[0]}#{ref[1]}"


def link_ref(link):
    return link["repository"]["nameWithOwner"].casefold(), link["number"]


class _Audit:
    def __init__(self, row, repository, lookup, tiers, stale):
        self.row, self.repository, self.lookup, self.tiers = row, repository, lookup, tiers
        self.body = row.get("body") or ""
        self.fields = ticket_fields(self.body, LABEL)
        self.record = record_kind(row, self.fields)
        self.open = row.get("state") != "closed"
        self.stale, self.findings = set(stale), []
        self.linked = "parent" in row
        if not self.linked:
            self.stale.add("issue_details")
        links = [link for link in row.get("pull_requests") or () if link["state"] == "OPEN"]
        self.pull_open = ((row.get("pull_request") or {}).get("state") or "").casefold() == "open"
        if "pulls" in self.stale and bool(links) == self.pull_open:
            self.stale.remove("pulls")
        self.pull_open = self.pull_open or len(links) > 1 or bool(links) and "pulls" in self.stale
        if row.get("blocked_by_stale"):
            self.stale.add("blocked_by")
        if tiers is None and self.record in WORK_RECORDS:
            self.stale.add("tiers")

    def add(self, field, code, message, *inputs, history=False, conclusive=True):
        self.findings.append({"field": field, "code": code, "message": message,
                              "scope": "active" if self.open and not history else "history",
                              "conclusive": conclusive and self.stale.isdisjoint({"issues", *inputs})})

    def refs(self, label):
        if not any(self.fields.get(label, ())):
            return None
        try:
            found = ticket_refs({label: self.fields[label][0]}, self.repository).get(label, ())
        except TicketRefused as error:
            self.add(label, "invalid", str(error))
            return None
        return {(repository.casefold(), number) for repository, number in found}

    def check_record(self):
        kind = (self.row.get("type") or {}).get("name")
        if self.record == "unclassified":
            self.add("Type", "unclassified", f"the issue type is {kind or 'not set'}, not Task, Bug or Feature")
        if self.record == "coordination" and kind in TICKET_TYPES:
            self.add("Type", "wrong-type", f"a coordination record is typed {kind}, which the loop starts")
        if "Record" in self.fields and self.record != "coordination":
            self.add("Record", "invalid", "'Record:' accepts only coordination")
        if "Standalone" in self.fields and self.record != "standalone":
            if not all(map(APPROVED.match, self.fields["Standalone"])):
                self.add("Standalone", "invalid", "'Standalone:' must be approved followed by the reason")
            elif self.row.get("author_association") not in TRUSTED:
                self.add("Standalone", "untrusted", "the issue author cannot approve a standalone ticket")
            elif self.row.get("parent"):
                self.add("Standalone", "drift", "the body approves a standalone ticket but GitHub links a parent",
                         "issue_details")

    def check_fields(self):
        work = self.record in WORK_RECORDS
        routes = list(route_problems(self.body, self.tiers)) if work else []
        if work and "top" in tier_kind_lines(self.body)[0]["Tier"]:
            routes.append(("Tier", "invalid", "the top tier only advises: no coder starts on it"))
        for problem in routes:
            self.add(*problem)
        routed = {field for field, _, _ in routes}
        for label in dict.fromkeys((*(WORKER if work else COMMON), *self.fields)):
            values = self.fields.get(label)
            if label in routed:
                continue
            if not values:
                self.add(label, "missing", f"missing '{label}:' line")
            elif len(values) > 1:
                self.add(label, "repeated", f"'{label}:' occurs {len(values)} times")
            elif label in LISTS:
                items, listed = authored_items(self.body, f"{label}:")
                count = len(items)
                if not count or count < listed or label == "Summary" and count > 3:
                    empty = f" and {listed - count} empty" if count < listed else ""
                    self.add(label, "invalid", f"'{label}:' must head {LISTS[label]}, found {count}{empty}")
            elif not values[0]:
                self.add(label, "empty", f"'{label}:' is empty")
        if work:
            self.check_work(routed)

    def check_work(self, routed):
        if any(self.fields.get("Owned paths", ())) and owned_pathspecs(self.body) is None:
            self.add("Owned paths", "invalid", "'Owned paths:' is not a comma-separated pathspec list or none")
        if any(self.fields.get("Branch", ())):
            try:
                check_branch(self.fields["Branch"][0])
            except TicketRefused as error:
                self.add("Branch", "invalid", str(error))
        labels = {label["name"] for label in self.row.get("labels") or ()}
        for field, values in tier_kind_lines(self.body)[0].items():
            named = {name for name in labels if name.startswith(f"{field.lower()}:")}
            if self.open and values and field not in routed and named != {f"{field.lower()}:{values[0]}"}:
                self.add(field, "drift", f"the body says {values[0]} but the labels say {', '.join(sorted(named)) or 'nothing'}")

    def check_placement(self):
        milestone, named = self.row.get("milestone"), self.fields.get("Milestone")
        if not milestone:
            self.add("Milestone", "missing", "the issue has no milestone")
        else:
            if self.open and milestone.get("state") == "closed":
                self.add("Milestone", "closed", f"milestone {milestone.get('title')!r} is closed")
            if named and named[0] and named[0] != milestone.get("title"):
                self.add("Milestone", "drift", f"the body names {named[0]!r} but the issue is in {milestone.get('title')!r}")
        if self.linked and not self.row.get("card"):
            self.add("Card", "missing", "the issue has no active project card", "issue_details")

    def check_parent(self):
        named = self.refs("Parent")
        link = self.row.get("parent")
        if not self.linked:
            return {"status": "unknown", "issue": None}
        ref = link_ref(link) if link else None
        if named is not None and named != ({ref} if ref else set()):
            said = ", ".join(map(ref_name, sorted(named))) or "none"
            self.add("Parent", "drift", f"the body names {said} but GitHub links {ref_name(ref) if ref else 'none'}",
                     "issue_details")
        if not link:
            if self.record not in ("task", "bug"):
                return {"status": "none", "issue": None}
            self.add("Parent", "missing", "GitHub links no parent and no standalone approval is recorded", "issue_details")
            return {"status": "missing", "issue": None}
        parent, stale = self.lookup(ref)
        if stale:
            self.stale.add("parent")
        problems = []
        if ((parent or {}).get("state") or link["state"]).casefold() == "closed":
            problems.append(("closed", f"parent {ref_name(ref)} is closed"))
        elif parent is None:
            problems.append(("unknown", f"tracking does not hold the type of parent {ref_name(ref)}"))
        if parent is not None:
            if record_kind(parent, ticket_fields(parent.get("body"), LABEL)) not in ("feature", "coordination"):
                problems.append(("wrong-type", f"parent {ref_name(ref)} is not a Feature or coordination record"))
        for code, message in problems:
            self.add("Parent", code, message, "issue_details", "parent")
        return {"status": problems[0][0] if problems else "ok", "issue": ref_name(ref)}

    def check_blockers(self):
        named = self.refs("Blocked by")
        links = {link_ref(link): link["state"].casefold() for link in self.row.get("blocked_by") or ()}
        unsettled = False
        if self.linked and named is not None:
            for ref in sorted(named ^ links.keys()):
                held, stale = (None, False) if ref in links else self.lookup(ref)
                unsettled = unsettled or stale
                state = links.get(ref) or (held or {}).get("state")
                message = (f"GitHub links blocker {ref_name(ref)}, which the body does not name" if ref in links
                           else f"the body names blocker {ref_name(ref)}, which GitHub does not link")
                self.add("Blocked by", "drift", message, "issue_details", "blocked_by",
                         history=state == "closed" and not stale, conclusive=not stale)
        if unsettled:
            self.stale.add("blocked_by")
        return {"active": [ref_name(ref) for ref, state in sorted(links.items()) if state != "closed"],
                "closed": [ref_name(ref) for ref, state in sorted(links.items()) if state == "closed"]}

    def protected(self):
        row, reasons = self.row, [f"lease:{lease['role']}" for lease in self.row.get("leases") or ()]
        if not self.open:
            return reasons
        if row.get("round"):
            reasons.append(f"round:{row['round']['state']}")
        if self.pull_open:
            reasons.append("pull request")
        waiting = row.get("waiting") or {}
        if waiting.get("questions") or waiting.get("question_hold"):
            reasons.append("question")
        stage = ((row.get("card") or {}).get("stage") or {}).get("name")
        if stage == HOLD_STATE or any(label["name"] in HOLD_LABELS for label in row.get("labels") or ()):
            reasons.append("hold")
        return reasons

    def status(self):
        if not self.open:
            return "history"
        if self.stale:
            return "inconclusive"
        return "review" if any(item["scope"] == "active" for item in self.findings) else "clear"


def audit_ticket(row, repository, lookup, tiers, stale=()):
    audit = _Audit(row, repository, lookup, tiers, stale)
    audit.check_record()
    audit.check_fields()
    audit.check_placement()
    parent, blockers = audit.check_parent(), audit.check_blockers()
    return {"record": audit.record, "type": (row.get("type") or {}).get("name"), "status": audit.status(),
            "stale": sorted(audit.stale), "protected": audit.protected(),
            "summary": authored_items(audit.body, "Summary:")[0], "parent": parent, "blockers": blockers,
            "findings": audit.findings}


def audit_report(repository, sample):
    active, history = [], []
    for row in sorted(sample["data"], key=lambda item: item["number"]):
        card = row.get("card") or {}
        queue = {field: (card.get(field) or {}).get("name") for field in ("status", "stage")}
        entry = {"issue": f"{repository}#{row['number']}", "title": row.get("title"), "url": row.get("html_url"),
                 "queue": queue} | row["contract"]
        (history if row.get("state") == "closed" else active).append(entry)
    queue = {}
    for entry in active:
        queue.setdefault(entry["queue"]["status"] or "no card", Counter())[entry["status"]] += 1
    return {"repository": repository, **{key: sample.get(key) for key in ("stale", "age_seconds", "error")},
            "records": Counter(entry["record"] for entry in active), "queue": queue,
            "needs_review": [entry["issue"] for entry in active if any(
                item["scope"] == "active" and item["conclusive"] for item in entry["findings"])],
            "inconclusive": [entry["issue"] for entry in active if entry["status"] == "inconclusive"],
            "in_use": [entry["issue"] for entry in active + history if entry["protected"]],
            "active": active, "history": history}


BUG_FIELDS = ("Observed", "Expected", "Reproduction")
MANUAL = (*WORKER, *OPTIONAL, "Do not touch", "Standalone", "Record", *BUG_FIELDS)


def manual_brief(text, role, tiers):
    head, _, body = text.partition("\n")
    if not head.startswith("# ") or not head[2:].strip():
        raise TicketRefused("the body file must start with a '# <title>' line")
    work = role != "Feature"
    labels = check_tier_and_kind(body, tiers)
    required = (*WORKER, *OPTIONAL, "Do not touch") if work else (*COMMON, "Acceptance")
    if role == "Bug":
        required += BUG_FIELDS
    allowed = set(required) | ({"Standalone"} if work else set(OPTIONAL))
    fields = {}
    for line in body.splitlines():
        key, colon, value = line.partition(":")
        if not colon:
            continue
        canonical = next((name for name in MANUAL if name.casefold() == key.strip().casefold()), None)
        if canonical is None:
            continue
        if key != canonical:
            raise TicketRefused(f"missing '{canonical}:' line or invalid spelling: {line!r}")
        if key not in allowed:
            raise TicketRefused(f"'{key}:' does not belong on a {role}")
        if key in fields:
            raise TicketRefused(f"'{key}:' occurs more than once")
        if key in LISTS:
            items, count = authored_items(body, key + ":")
            if value.strip() or not items or len(items) != count or key == "Summary" and count > 3:
                raise TicketRefused(f"'{key}:' must head {LISTS[key]}")
        elif not value.startswith(" ") or not value.strip():
            raise TicketRefused(f"expected '{key}: <value>'")
        fields[key] = value.strip()
    for key in required:
        if key not in fields:
            raise TicketRefused(f"missing '{key}:' line")
    if work:
        if fields["Tier"] == "top":
            raise TicketRefused("the top tier only advises")
        if owned_pathspecs(body) is None or any(
                not re.fullmatch(r"`[^`]+`|[^`]+", part.strip()) for part in fields["Owned paths"].split(",")):
            raise TicketRefused("'Owned paths:' must be comma-separated repository-relative pathspecs or none")
        value = fields["Branch"]
        check_branch(value)
        branch = branch_name(value)
        if (not branch or not re.fullmatch(rf"(?:`{re.escape(branch)}`|{re.escape(branch)})(?:\. PR into [^\s]+\.?)?", value)
                or re.search(r"[\x00-\x20\x7f~^:?*\[\\]|\.\.|@\{|\.$", branch)
                or any(not part or part.startswith(".") or part.endswith(".lock") for part in branch.split("/"))):
            raise TicketRefused("invalid 'Branch:' name")
        if fields["Parent"].casefold() == "none":
            if not APPROVED.match(fields.get("Standalone", "")):
                raise TicketRefused("Parent: none requires Standalone: approved followed by a reason")
        elif "Standalone" in fields:
            raise TicketRefused("a standalone ticket cannot have a parent")
    return head[2:].strip(), body.strip() + "\n", fields, labels
