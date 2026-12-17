import re
from urllib.parse import urlsplit

from fleet.github.checkout import git
from fleet.loop.escalation import timestamp, trusted
from fleet.loop.run.followups import changed_at
from fleet.ticket_contract import acceptance_items

EVIDENCE = re.compile(r"\(evidence:\s*([a-z0-9][a-z0-9-]*)\)")
POSTED = re.compile(r"Evidence:\s*([a-z0-9][a-z0-9-]*)")
COMMIT = re.compile(r"\b[0-9a-f]{10,40}\b")


def evidence_names(issue):
    names = EVIDENCE.findall(issue.get("body") or "")
    for row in trusted(issue.get("comments") or []):
        if row["body"].lstrip().startswith("Ruling:"):
            names += EVIDENCE.findall(row["body"])
    return list(dict.fromkeys(names))


def evidence_problem(worktree, issue, sha):
    names = evidence_names(issue)
    if not names:
        return None
    tree = tree_of(worktree, sha)
    if tree is None:
        raise OSError(f"could not read the tree of {sha}")
    posted = set()
    for row in trusted(issue.get("comments") or []):
        match = POSTED.match(row["body"].lstrip().lstrip("#").lstrip())
        if match and match[1] in names and any(
                sha.startswith(token) or tree_of(worktree, token) == tree for token in COMMIT.findall(row["body"])):
            posted.add(match[1])
    missing = [name for name in names if name not in posted]
    if missing:
        return (f"no evidence posted for {', '.join(missing)}: post one issue comment each, starting "
                f"'Evidence: <name>' and naming {sha} or a commit with the same tree")
    return None


def diagnosis_problem(worktree, issue, sha, base, paths):
    commits = [row for row in added_commits(worktree, sha, base)
               if len(row[2]) == 1 or introduced(worktree, row, base, ["."])]
    if not commits:
        raise OSError(f"could not read the commits {sha} adds to {base}")
    started, (first, _, parents) = min(row[1] for row in commits), commits[0]
    baseline = parents[0] if len(parents) == 1 else base_parent(worktree, parents, base)
    if baseline is None:
        raise OSError(f"could not tell which base commit {first} started from")
    for row in trusted(issue.get("comments") or []):
        match = POSTED.match(row["body"].lstrip().lstrip("#").lstrip())
        if (match and match[1] == "diagnosis" and timestamp(row.get("created_at")) and changed_at(row) <= started
                and any(covers(worktree, token, baseline, paths) for token in COMMIT.findall(row["body"]))):
            return None
    return ("no diagnosis was recorded before the first commit: the issue needs a trusted comment, unedited since the "
            "fix began, that starts 'Evidence: diagnosis' and names a base commit the branch started from or an earlier "
            "one with the same approved files. If the fix came first, use fleet ask")


def history_problem(worktree, decision, sha, base):
    uncovered = set()
    for row in added_commits(worktree, sha, base):
        grant = decision.in_force(row[1])
        specs = [".", *(f":(exclude,glob){path}" for path in (grant.paths if grant else ()))]
        uncovered |= introduced(worktree, row, base, specs)
    if uncovered:
        return (f"commits changed paths that no grant covered at the time: {', '.join(sorted(uncovered))}. "
                "A later grant or a revert does not approve them. Use fleet ask")
    return None


def added_commits(worktree, sha, base):
    code, output = git(worktree, "log", "--reverse", "--topo-order", "--format=%H %ct %P", f"{base}..{sha}")
    if code:
        raise OSError(f"could not read the commits {sha} adds to {base}: {output}")
    rows = [line.split() for line in output.splitlines()]
    if any(len(row) < 3 for row in rows):
        raise OSError(f"could not read where the commits {sha} adds to {base} started: {output}")
    return [(commit, int(at), parents) for commit, at, *parents in rows]


def introduced(worktree, row, base, specs):
    commit, _, parents = row
    if len(parents) == 1:
        return listed(worktree, "diff", parents[0], commit, specs=specs)
    if len(parents) > 2:
        raise OSError(f"could not tell what the merge {commit} changed itself, because it joins {len(parents)} commits")
    names = listed(worktree, "show", "--format=", "--remerge-diff", commit, specs=specs)
    inherited = base_parent(worktree, parents, base) if names else None
    return names & listed(worktree, "diff", inherited, commit, specs=specs) if inherited else names


def base_parent(worktree, parents, base):
    merged = [parent for parent in parents if in_history(worktree, parent, base)]
    return next((parent for parent in merged if all(in_history(worktree, other, parent) for other in merged)), None)


def listed(worktree, command, *args, specs):
    code, output = git(worktree, command, "--name-only", "--no-renames", "-z", *args, "--", *specs)
    if code:
        raise OSError(f"could not list the paths changed by {args[-1]}: {output}")
    return set(output.split("\0")[:-1])


def covers(worktree, token, baseline, paths):
    return (in_history(worktree, token, baseline) and git(
        worktree, "diff", "--quiet", token, baseline, "--", *(f":(glob){path}" for path in paths))[0] == 0)


def in_history(worktree, token, head):
    return git(worktree, "merge-base", "--is-ancestor", token, head)[0] == 0


def tree_of(worktree, commit):
    code, output = git(worktree, "rev-parse", "--verify", "--quiet", f"{commit}^{{tree}}")
    return None if code else output


MAP_HEADING = re.compile(r"#+\s*ruling map\s*", re.IGNORECASE)
MAP_ENTRY = re.compile(r"\s*[-*]?\s*(Acceptance|Ruling)\s+(\d+)\s*:(.*)", re.IGNORECASE)
LINK = re.compile(r"https?://\S+")
HOST = re.compile(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)*")


def rulings(issue):
    return [row for row in trusted(issue.get("comments") or []) if row["body"].lstrip().startswith("Ruling:")]


def ruling_map(progress):
    entries, inside = {}, False
    for line in progress.splitlines():
        if line.startswith("#"):
            inside = bool(MAP_HEADING.fullmatch(line.strip()))
        elif inside and (match := MAP_ENTRY.fullmatch(line)):
            entries[(match[1].capitalize(), int(match[2]))] = match[3]
    return entries


def mapping_problem(worktree, issue, sha, progress):
    members = issue.get("ticket_members", [issue])
    acceptance = (text for member in members for text in acceptance_items(member.get("body")))
    items = [("Acceptance", number, text) for number, text in enumerate(acceptance, 1)]
    for number, row in enumerate((row for member in members for row in rulings(member)), 1):
        text = row["body"].lstrip().removeprefix("Ruling:").strip().partition("\n")[0]
        items.append(("Ruling", number, f"{row['html_url']}: {text}" if row.get("html_url") else text))
    entries = ruling_map(progress)
    missing = [f"{kind} {number} ({summary(text)})" for kind, number, text in items
               if not mapped(worktree, entries.get((kind, number), ""), sha)]
    if missing:
        return ("progress.md must map each trusted Ruling: comment and acceptance item to a commit on the branch "
                "or an evidence link, one '- Acceptance <n>: <sha or link>' or '- Ruling <n>: <sha or link>' line "
                f"each under a '## Ruling map' heading; unmapped: {'; '.join(missing)}")
    return None


def summary(text, limit=160):
    return text if len(text) <= limit else text[:limit - 1] + "…"


def mapped(worktree, target, sha):
    if any(usable_link(link) for link in LINK.findall(target)):
        return True
    return any(in_history(worktree, token, sha) for token in COMMIT.findall(target))


def usable_link(link):
    try:
        parsed = urlsplit(link)
        host = parsed.hostname
        _ = parsed.port
    except ValueError:
        return False
    return bool(host and HOST.fullmatch(host))
