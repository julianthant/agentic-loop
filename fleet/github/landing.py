import json
import re
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote

from fleet.github.checkout import PINNED, _credentials, git
from fleet.github.client import GitHub, GitHubError, gh
from fleet.github.branches import worker_branch_problem
from fleet.store.authors import COMMIT

SAFE_GITHUB_REASONS = frozenset({
    "operator_approval_paths must list repository-relative paths",
    "landing requires the ticket's configured task branch",
    "landing worktree does not match the ticket branch",
    "landing worktree has local changes",
    "landing base moved during fetch",
    "landing worktree moved before conflict routing",
    "landing worktree changed during merge preparation",
    "landing merge does not match the previewed tree or ancestry",
    "landing worktree contains an unexpected commit",
    "landing push no longer matches the prepared worktree",
    "incomplete pull request search for the ticket branch",
    "ticket branch has a pull request targeting a different base or more than one pull request",
    "the ticket pull request already has auto-merge enabled",
    "GitHub did not confirm the ticket draft",
    "pull request head changed before enabling landing",
    "the remote task branch no longer matches the recorded landing head",
})

PULL_FIELDS = """
    id number state isDraft title body lastEditedAt headRefOid headRefName baseRefName
    mergeable mergeStateStatus autoMergeRequest { enabledAt }
    headRepository { nameWithOwner }
    baseRef { branchProtectionRule { requiresStatusChecks requiredStatusCheckContexts } }
"""
FIND_PULL = """
query LandingPull($owner: String!, $name: String!, $branch: String!) {
  repository(owner: $owner, name: $name) {
    pullRequests(first: 10, headRefName: $branch, states: [OPEN]) {
      nodes { %s }
      pageInfo { hasNextPage }
    }
  }
}""" % PULL_FIELDS
MAKE_DRAFT = """
mutation LandingDraft($id: ID!) {
  convertPullRequestToDraft(input: {pullRequestId: $id}) { pullRequest { isDraft } }
}"""


SAFE_FAILURE_PREFIX = re.compile(
    r"^(could not preview the landing merge|could not read required checks|could not (?:ready|merge) PR #[0-9]+):"
)


def failure_reason(detail):
    if detail.startswith("GitHub GraphQL failed:") and "rate limit" in detail.lower():
        reset = re.search(r"reset_at=([0-9]{1,10})$", detail)
        when = datetime.fromtimestamp(int(reset[1]), UTC) if reset else None
        timing = f"resets at {when:%Y-%m-%d %H:%M:%S} UTC" if when else "reset time unavailable"
        return f"GitHub GraphQL rate limit reached, {timing}"
    if detail in SAFE_GITHUB_REASONS:
        return detail
    if failure := SAFE_FAILURE_PREFIX.match(detail):
        return failure[1]
    if command := re.match(r"git ([a-z-]+) failed:", detail):
        verb = "merge" if command[1] == "-c" else command[1]
        return f"git {verb} failed during landing"
    return "GitHub did not complete a landing request"


def conflicting(pull):
    return pull.get("mergeable") == "CONFLICTING" or pull.get("mergeStateStatus") == "DIRTY"


class LandingGit:
    def __init__(self, orca, path, branch, base):
        if worker_branch_problem(branch) or branch == base:
            raise GitHubError("landing requires the ticket's configured task branch")
        self.orca, self.path, self.branch, self.base = orca, path, branch, base
        self.local = getattr(orca, "environment", None) in (None, "local")

    def run(self, *args, where=None):
        where = where or self.path
        if self.local:
            credentials = _credentials() if args[0] == "push" else ()
            return git(where, *credentials, *PINNED, *args)
        return self.orca.terminal_output(["git", "-C", where, *PINNED, *args], self.orca.timeout)

    def checked(self, *args, where=None):
        code, output = self.run(*args, where=where)
        if code:
            raise GitHubError(f"git {args[0]} failed: {output}")
        return output.strip()

    def missing(self):
        return bool(self.run("rev-parse", "--show-toplevel")[0])

    def restore(self, checkout, head):
        self.checked("fetch", "--no-tags", "--no-recurse-submodules", "--refmap=", "origin",
                     f"refs/heads/{self.branch}", where=checkout)
        if self.checked("rev-parse", "FETCH_HEAD", where=checkout) != head:
            raise GitHubError("the remote task branch no longer matches the recorded landing head")
        listing = self.checked("worktree", "list", "--porcelain", "-z", where=checkout)
        for entry in listing.split("\0\0"):
            fields = entry.split("\0")
            if (fields[0] == f"worktree {self.path}" and f"branch refs/heads/{self.branch}" in fields
                    and any(field.split(" ", 1)[0] == "prunable" for field in fields)):
                self.checked("worktree", "remove", "--", self.path, where=checkout)
                break
        self.checked("worktree", "add", "-B", self.branch, self.path, head, where=checkout)

    def ticket_checkout(self):
        code, root = self.run("rev-parse", "--show-toplevel")
        if code:
            return False
        root = root.strip()
        same_root = Path(root).resolve() == Path(self.path).resolve() if self.local else root == self.path
        code, ref = self.run("symbolic-ref", "HEAD")
        return same_root and not code and ref.strip() == f"refs/heads/{self.branch}"

    def worktree_head(self):
        top = self.checked("rev-parse", "--show-toplevel")
        same_root = Path(top).resolve() == Path(self.path).resolve() if self.local else top == self.path
        if not same_root or self.checked("symbolic-ref", "HEAD") != f"refs/heads/{self.branch}":
            raise GitHubError("landing worktree does not match the ticket branch")
        if self.checked("status", "--porcelain", "--ignore-submodules=none"):
            raise GitHubError("landing worktree has local changes")
        return self.checked("rev-parse", "HEAD")

    def fetch_base(self, expected):
        self.checked("fetch", "--no-tags", "--no-recurse-submodules", "--refmap=", "origin", f"refs/heads/{self.base}")
        if not self.ancestor(expected, self.checked("rev-parse", "FETCH_HEAD")):
            raise GitHubError("landing base moved during fetch")

    def merge_tree(self, reviewed, base, *, pathless=False):
        code, output = self.run("merge-tree", "--write-tree", "--name-only", "--no-messages", reviewed, base)
        tree, *paths = output.splitlines() or [""]
        if code not in (0, 1) or not COMMIT.fullmatch(tree) or (code and not any(paths) and not pathless):
            raise GitHubError(f"could not preview the landing merge: {output}")
        return tree, tuple(dict.fromkeys(filter(None, paths))) if code else ()

    def prepare(self, reviewed, base):
        local = self.worktree_head()
        self.fetch_base(base)
        tree, conflicts = self.merge_tree(reviewed, base)
        if conflicts:
            if local != reviewed:
                raise GitHubError("landing worktree moved before conflict routing")
            return None, conflicts
        if local == reviewed:
            if self.worktree_head() != reviewed:
                raise GitHubError("landing worktree changed during merge preparation")
            self.checked("-c", "user.name=Fleet", "-c", "user.email=fleet@localhost",
                         "-c", f"branch.{self.branch}.mergeOptions=", "merge", "--no-edit", "--no-ff", "--no-squash",
                         "--no-autostash", "--no-overwrite-ignore", "--strategy=ort", base)
            local = self.worktree_head()
        if (self.checked("rev-parse", f"{local}^{{tree}}") != tree
                or not self.ancestor(reviewed, local) or not self.ancestor(base, local)):
            raise GitHubError("landing merge does not match the previewed tree or ancestry")
        if local != reviewed and self.checked("show", "-s", "--format=%P", local).split() != [reviewed, base]:
            raise GitHubError("landing worktree contains an unexpected commit")
        return local, ()

    def ancestor(self, base, head):
        code, output = self.run("merge-base", "--is-ancestor", base, head)
        if code not in (0, 1):
            raise GitHubError(f"git merge-base failed: {output}")
        return code == 0

    def approval_diff(self, base, head, paths):
        return self.checked("diff", "--raw", "-z", "--no-abbrev", "--no-renames", "--ignore-submodules=none",
                            "--no-ext-diff", base, head, "--", *(f":(top,literal){path}" for path in paths))

    def approved(self, base, head, paths, approvals):
        if not isinstance(paths, list) or any(
            not isinstance(path, str) or not path or path.startswith("/") or ".." in path.split("/")
            or "\\" in path or "\0" in path for path in paths
        ):
            raise GitHubError("operator_approval_paths must list repository-relative paths")
        if not paths:
            return True
        delta = self.approval_diff(base, head, paths)
        if not delta:
            return True
        for sha in approvals:
            prior = self.checked("rev-parse", f"--disambiguate={sha}")
            if prior == head:
                return True
            if not COMMIT.fullmatch(prior) or self.checked("cat-file", "-t", prior) != "commit":
                continue
            code, origin = self.run("merge-base", base, prior)
            if not code and self.approval_diff(origin.strip(), prior, paths) == delta:
                return True
        return False

    def equivalent(self, reviewed, base, head, allowed, *, pathless=False):
        if self.worktree_head() != head or not self.ancestor(base, head):
            return False
        origin = self.checked("merge-base", reviewed, base)
        scope = ["--", ".", *(f":(top,exclude,literal){path}" for path in allowed)]
        stages = self.checked("range-diff", "--no-color", "--no-patch", f"{origin}..{reviewed}", f"{base}..{head}",
                              *scope)
        if any(not re.match(r"^\s*\d+:\s+\S+\s+=\s+\d+:", line) for line in stages.splitlines()):
            return False
        tree, _ = self.merge_tree(reviewed, base, pathless=pathless)
        return not self.checked("diff", "--no-ext-diff", "--name-only", tree, head, *scope)

    def push(self, prior, head):
        ref = f"refs/heads/{self.branch}"
        if self.worktree_head() != head or not self.ancestor(prior, head):
            raise GitHubError("landing push no longer matches the prepared worktree")
        self.checked("push", "--recurse-submodules=no", f"--force-with-lease={ref}:{prior}", "origin", f"{head}:{ref}")


class LandingPulls:
    def __init__(self, repo, branch, base):
        self.repo, self.branch, self.base = repo, branch, base
        self.github = GitHub()

    def listed(self, query_text=FIND_PULL):
        owner, name = self.repo.split("/")
        response = self.github.graphql(query_text, {"owner": owner, "name": name, "branch": self.branch})
        query = response["repository"]["pullRequests"]
        if query.get("pageInfo", {}).get("hasNextPage"):
            raise GitHubError("incomplete pull request search for the ticket branch")
        return [pull for pull in query["nodes"]
                if ((pull.get("headRepository") or {}).get("nameWithOwner") or "").casefold() == self.repo.casefold()]

    def operator_pull(self):
        query = FIND_PULL.replace(PULL_FIELDS, PULL_FIELDS + """
            authorAssociation reviewDecision closingIssuesReferences(first: 1) { totalCount }
            labels(first: 100) { nodes { name } pageInfo { hasNextPage } }
            latestOpinionatedReviews(first: 100) {
                nodes { id state authorAssociation commit { oid } }
                pageInfo { hasNextPage }
            }
        """)
        pulls = self.listed(query)
        if len(pulls) == 1 and pulls[0]["baseRefName"] == self.base:
            return pulls[0]

    def find(self):
        pulls = self.listed()
        if len(pulls) > 1 or pulls and pulls[0]["baseRefName"] != self.base:
            raise GitHubError("ticket branch has a pull request targeting a different base or more than one pull request")
        return pulls[0] if pulls else None

    def history(self):
        query = FIND_PULL.replace("[OPEN]", "[OPEN, CLOSED, MERGED]")
        return self.listed(query.replace(PULL_FIELDS, PULL_FIELDS + " baseRefOid mergeCommit { oid }"))

    def force_merge(self, head, before_merge):
        def current():
            pulls = self.listed(FIND_PULL.replace("[OPEN]", "[OPEN, MERGED]"))
            opened = [p for p in pulls if p["state"] == "OPEN"]
            candidates = opened or [p for p in pulls if p["state"] == "MERGED" and p["headRefOid"] == head
                                    and p["baseRefName"] == self.base]
            if len(candidates) != 1:
                raise GitHubError("expected one ticket pull request")
            pull = candidates[0]
            if (pull["headRefName"], pull["baseRefName"], pull["headRefOid"]) != (self.branch, self.base, head):
                raise GitHubError("pull request branch, base or head differs from the recorded round")
            if pull["state"] == "OPEN":
                if conflicting(pull):
                    raise GitHubError(f"PR #{pull['number']} has a merge conflict with {self.base}")
                if pull.get("mergeable") != "MERGEABLE":
                    raise GitHubError(f"PR #{pull['number']} mergeability is unknown, retry later")
            return pull

        pull = current()
        if pull["state"] == "MERGED":
            return pull
        number = pull["number"]
        before_merge(pull)
        if pull["isDraft"]:
            self.cli("ready", number)
        ready = current()
        if ready["number"] != number:
            raise GitHubError("ticket pull request changed before the admin merge")
        if ready["state"] == "MERGED":
            return ready
        self.cli("merge", number, "--admin", "--merge", "--match-head-commit", head)
        receipt = current()
        if receipt["number"] != number or receipt["state"] != "MERGED":
            raise GitHubError(f"GitHub has not confirmed the merge of PR #{number}")
        return receipt

    def disarm_conflict(self, pull):
        current = self.find()
        if (not current or current["id"] != pull["id"] or current["headRefOid"] != pull["headRefOid"]
                or not current["autoMergeRequest"] or not conflicting(current)):
            return False
        self.cli("merge", current["number"], "--disable-auto")
        current = self.find()
        if not current or current["id"] != pull["id"] or current["headRefOid"] != pull["headRefOid"]:
            return False
        self.draft(current)
        return True

    def draft(self, pull):
        if pull["autoMergeRequest"]:
            raise GitHubError("the ticket pull request already has auto-merge enabled")
        if not pull["isDraft"]:
            receipt = self.github.graphql(MAKE_DRAFT, {"id": pull["id"]})
            if not receipt["convertPullRequestToDraft"]["pullRequest"]["isDraft"]:
                raise GitHubError("GitHub did not confirm the ticket draft")

    def create(self, title, body):
        return self.github.rest("POST", f"repos/{self.repo}/pulls",
                                {"head": self.branch, "base": self.base, "title": title,
                                 "draft": True, "body": body})

    def requires_check(self, name, pull=None):
        rule = ((pull or {}).get("baseRef") or {}).get("branchProtectionRule") or {}
        if rule.get("requiresStatusChecks") and name in rule.get("requiredStatusCheckContexts", []):
            return True
        return name in self.required_contexts(pull)

    def required_contexts(self, pull):
        rule = ((pull or {}).get("baseRef") or {}).get("branchProtectionRule") or {}
        classic = rule["requiredStatusCheckContexts"] if rule.get("requiresStatusChecks") else []
        result = gh(["api", "--paginate", f"repos/{self.repo}/rules/branches/{quote(self.base, safe='')}", "--jq",
                     '.[] | select(.type == "required_status_checks") | .parameters.required_status_checks[].context'],
                    None)
        if result.returncode:
            raise GitHubError("could not read required checks: base branch rules unavailable")
        return set(classic) | set(result.stdout.decode().splitlines())

    def required_checks(self, pull):
        result = gh(["pr", "checks", str(pull["number"]), "--repo", self.repo,
                     "--required", "--json", "bucket,name,link,completedAt,workflow"], None)
        stderr = result.stderr.decode(errors="replace").strip()
        if result.returncode == 1 and stderr.startswith("no required checks reported"):
            return False, []
        try:
            rows = json.loads(result.stdout)
            buckets = {"pass", "skipping", "pending", "fail", "cancel"}
            if (not isinstance(rows, list) or result.returncode not in (0, 1, 8)
                    or any(row["bucket"] not in buckets or not isinstance(row["name"], str) for row in rows)):
                raise ValueError("invalid required check result")
        except (ValueError, KeyError, TypeError) as error:
            raise GitHubError(f"could not read required checks: {stderr or error}") from error
        return any(row["bucket"] == "pending" for row in rows), rows

    def enable(self, pull, head):
        if pull["headRefOid"] != head:
            raise GitHubError("pull request head changed before enabling landing")
        number = pull["number"]
        if pull["autoMergeRequest"]:
            return
        if pull["isDraft"]:
            self.cli("ready", number)
        self.cli("merge", number, "--auto", "--merge", "--match-head-commit", head)

    def close(self, resource, number):
        return self.github.rest("PATCH", f"repos/{self.repo}/{resource}/{number}", {"state": "closed"})

    def rewrite(self, number, title, body):
        return self.github.rest("PATCH", f"repos/{self.repo}/pulls/{number}", {"title": title, "body": body})

    def cli(self, verb, number, *args):
        result = gh(["pr", verb, str(number), "--repo", self.repo, *args], None)
        if result.returncode:
            raise GitHubError(f"could not {verb} PR #{number}: {result.stderr.decode(errors='replace').strip()}")
