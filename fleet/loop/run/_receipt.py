from fleet.finish import merged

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


def resolve_receipt(state, candidates, *, default_base, require_base=False):
    opened = landed = None
    for pull in sorted(candidates, key=lambda item: int(item["number"])):
        head = pull.get("head") or {}
        repo = (head.get("repo") or {}).get("full_name") or ""
        source = (pull.get("repository") or {}).get("nameWithOwner")
        base = (pull.get("base") or {}).get("ref", None if require_base else default_base)
        local = not state or not source or source.casefold() == state.repository.casefold()
        if merged(pull):
            if (state and local and state.head_sha and repo.casefold() == state.repository.casefold()
                    and (head.get("ref"), head.get("sha"), base) == (state.branch, state.head_sha, default_base)):
                return "settle", pull
            landed = pull
        elif local and pull.get("state", "").lower() == "open":
            if not state or ((not repo or repo.casefold() == state.repository.casefold())
                             and head.get("ref", state.branch) == state.branch and base in (None, default_base)):
                opened = pull
    if opened:
        return "open", opened
    if landed:
        return ("mismatch" if state else "settle"), landed
    return "none", None
