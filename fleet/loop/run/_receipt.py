from fleet.finish import merged
from fleet.github.checkout import git
from fleet.store.authors import COMMIT

MISMATCH = "A recorded PR merged on a different head or base. Inspect before cleaning up."


def receipt_candidates(tracking, repo, registered, linked=None):
    numbers = set(registered)
    if linked:
        source = (linked.get("repository") or {}).get("nameWithOwner") or repo
        if source.casefold() != repo.casefold():
            if not registered:
                return [linked]
            linked = None
        else:
            numbers.add(str(linked["number"]))
    if not numbers:
        return []
    pulls = {str(number): item for number, item in tracking.pulls(repo).items() if str(number) in numbers}
    if linked:
        number = str(linked["number"])
        if number not in pulls or merged(linked) and not merged(pulls[number]):
            pulls[number] = linked
    return list(pulls.values())


def resolve_receipt(state, candidates, *, default_base, require_base=False, root=None):
    batches = []
    opened = landed = None
    for pull in sorted(candidates, key=lambda item: int(item["number"])):
        head = pull.get("head") or {}
        repo = (head.get("repo") or {}).get("full_name") or ""
        source = (pull.get("repository") or {}).get("nameWithOwner")
        base = (pull.get("base") or {}).get("ref", None if require_base else default_base)
        local = not state or not source or source.casefold() == state.repository.casefold()
        if merged(pull):
            if state and local and state.head_sha and repo.casefold() == state.repository.casefold():
                if (head.get("ref"), head.get("sha"), base) == (state.branch, state.head_sha, default_base):
                    return "settle", pull
                if (pull.get("base") or {}).get("ref") == default_base:
                    batches.append(pull)
            landed = pull
        elif local and pull.get("state", "").lower() == "open":
            if not state or ((not repo or repo.casefold() == state.repository.casefold())
                             and head.get("ref", state.branch) == state.branch and base in (None, default_base)):
                opened = pull
    if opened:
        return "open", opened
    if root and state and COMMIT.fullmatch(state.head_sha or ""):
        for pull in batches:
            sha = pull.get("merge_commit_sha")
            if not isinstance(sha, str) or not COMMIT.fullmatch(sha):
                continue
            try:
                code, _ = git(root, "merge-base", "--is-ancestor", state.head_sha, sha)
            except Exception:
                continue
            if code == 0:
                return "settle", pull
    if landed:
        return ("mismatch" if state else "settle"), landed
    return "none", None


def settle_merged(store, state, pull, log=None):
    number = pull["number"]
    head = pull.get("head") or {}
    source = (pull.get("repository") or {}).get("nameWithOwner") or state.repository
    local = source.casefold() == state.repository.casefold()
    if local and (head.get("ref"), head.get("sha")) == (state.branch, state.head_sha):
        return store.settle_merged(state, number, log)
    with store._transaction(immediate=True):
        if not store.settle_merged(state, number, log):
            return False
        for item in store.owned(state.issue):
            if item.kind == "pr" and item.identity == str(number):
                store.forget_owned(item)
                if local:
                    store.record_owned(state.issue, "pr", "", item.identity, state.branch, state.head_sha)
        return True
