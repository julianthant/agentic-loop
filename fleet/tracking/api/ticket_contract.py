from fleet.config.machine import load_machine
from fleet.ticket_contract import audit_ticket


def contracts(poller, projects, repo, sources, *, whole=False):
    names = {name.casefold(): name for name in projects}
    stale = {name for name in ("issues", "issue_details", "pulls") if sources[name].get("stale")}
    found = {}
    try:
        tiers = load_machine()["tiers"]
    except (OSError, ValueError):
        tiers = None

    def lookup(ref):
        if ref not in found:
            name, number = names.get(ref[0]), ref[1]
            if name is None:
                found[ref] = None, False
            else:
                sample = (sources if whole and name == repo else poller.issue_snapshot(name, number)[0])["issues"]
                found[ref] = (sample["data"] or {}).get(number), bool(sample.get("stale"))
        return found[ref]

    return lambda row: audit_ticket(row, repo, lookup, tiers, stale)


def issue_row(cards, repo, number, row, details, leases, pulls, contract, *, round_state=None, waiting=None, tracked=True):
    active = [card for card in details.get("cards", []) if not card.get("isArchived")]
    refs = details.get("pull_requests", [])
    pull = next((ref for ref in refs if ref["state"] == "OPEN"), refs[0] if refs else None)
    if pull and pull["repository"]["nameWithOwner"].casefold() == repo.casefold():
        cached = pulls.get(pull["number"], pull)
        if pull["state"] == "MERGED" and not cached.get("merged_at"):
            cached = cached | {"state": "MERGED"}
        pull = cached
    revision = details.get("card_revision", 0)
    card = cards.read(repo, number, active[0] if active else None, revision, tracked=tracked)
    public_details = {key: value for key, value in details.items()
                      if key not in {"card_revision", "cards", "detail_poll_start"}}
    built = row | public_details | {"card": card, "leases": leases, "pull_request": pull,
                                    "round": round_state, "waiting": waiting}
    return built | {"contract": contract(built)}
