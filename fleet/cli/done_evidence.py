import re

from fleet.github.checkout import git
from fleet.journal import (HOST as HOST, LINK, MAP_ENTRY as MAP_ENTRY, MAP_HEADING as MAP_HEADING,
                           last_handback, ruling_map, ruling_since, ruling_text, summary, trusted_rulings, usable_link)
from fleet.loop.escalation import timestamp, trusted
from fleet.loop.proof import COMMIT, posted
from fleet.loop.run.followups import changed_at
from fleet.ticket_contract import acceptance_items

EVIDENCE = re.compile(r"\(evidence:\s*([a-z0-9][a-z0-9-]*)\)")
POSTED = re.compile(r"Evidence:\s*([a-z0-9][a-z0-9-]*)")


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
    comments = issue.get("comments") or []
    missing = [name for name in names
               if not posted(comments, name, sha, lambda token: tree_of(worktree, token) == tree)]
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


def rulings(issue):
    return trusted_rulings(issue.get("comments") or [])


def mapping_problem(worktree, issue, sha, progress):
    members = issue.get("ticket_members", [issue])
    acceptance = (text for member in members for text in acceptance_items(member.get("body")))
    items = [("Acceptance", number, text) for number, text in enumerate(acceptance, 1)]
    handback = last_handback(progress)
    since = handback[0] if handback is not None else None
    for number, row in enumerate((row for member in members for row in rulings(member)), 1):
        if not ruling_since(row, since):
            continue
        text = ruling_text(row)
        items.append(("Ruling", number, f"{row['html_url']}: {text}" if row.get("html_url") else text))
    entries = ruling_map(progress)
    missing = [f"{kind} {number} ({summary(text)})" for kind, number, text in items
               if not mapped(worktree, entries.get((kind, number), ""), sha)]
    if missing:
        scope = "since the last successful handback " if since is not None else ""
        return (f"progress.md must map each acceptance item and each trusted Ruling: comment {scope}to a commit "
                "on the branch or an evidence link, one '- Acceptance <n>: <sha or link>' or "
                f"'- Ruling <n>: <sha or link>' line each under a '## Ruling map' heading; unmapped: {'; '.join(missing)}")
    return None


def mapped(worktree, target, sha):
    if any(usable_link(link) for link in LINK.findall(target)):
        return True
    return any(in_history(worktree, token, sha) for token in COMMIT.findall(target))
