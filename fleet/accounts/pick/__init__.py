"""Choose seats from account and lease snapshots without probing a provider."""

import re
from collections import Counter
from dataclasses import dataclass
from time import time

from fleet.store.accounts import AccountKey

LEASE_DEAD_AGE = 15 * 60
_FAMILY_ALIASES = {
    "opus": "claude",
    "sonnet": "claude",
    "haiku": "claude",
    "fable": "claude",
}
_WINDOW_STOPWORDS = frozenset({"and", "or", "model", "models", "other", "all", "limit", "remaining"})


@dataclass(frozen=True)
class SeatPick:
    route: str | None = None
    account: AccountKey | None = None
    wait_reasons: tuple[str, ...] = ()


def pick_seat(
    tier, kind, role, tiers, accounts, leases, *, now, limits=None,
    host=None, coder_route=None, override=None,
):
    """Return a seat, a wait with reasons, or an empty result for UI review."""
    if role not in {"coder", "reviewer"}:
        raise ValueError("Seat role must be coder or reviewer")
    ui = kind.casefold() == "ui"
    if ui and role == "reviewer":
        return SeatPick()
    coder_model = None
    if role == "reviewer":
        if coder_route is None:
            raise ValueError("Reviewer seat choice requires the coder route")
        coder_model = coder_route.split("/")[1]

    routes = (override,) if override is not None else tiers.get(tier, ())
    if ui and override is None:
        routes = tuple(route for route in routes if route.startswith("claude/"))
    if not routes:
        reason = "tier has no Claude route" if ui and tier in tiers else "tier has no configured routes"
        return SeatPick(wait_reasons=(reason,))

    live = [lease for lease in leases if now - lease.updated_at < LEASE_DEAD_AGE]
    sessions = Counter((lease.session.route.split("/")[0], lease.session.account) for lease in live)
    family_sessions = Counter(
        (lease.session.route.split("/")[0], lease.session.account, model_family(lease.session.route))
        for lease in live
    )
    candidates = [account for account in accounts if host is None or account.key.host == host]
    limits = limits or {}
    reasons = []
    for route in routes:
        if ui and not route.startswith("claude/"):
            reasons.append(f"{route}: UI requires a Claude route")
            continue
        seat, effective, blockers = _pick_account(
            route, candidates, sessions, family_sessions, limits, now, coder_model,
        )
        if seat is not None:
            return SeatPick(effective, seat)
        reasons.append(f"{route}: {blockers}")
    return SeatPick(wait_reasons=tuple(reasons))


def model_family(route):
    """Return the normalized model family for a route string."""
    parts = route.split("/")
    model = parts[1] if len(parts) > 1 else parts[0]
    token = re.split(r"[-_./\s]+", model.casefold(), maxsplit=1)[0]
    return _FAMILY_ALIASES.get(token, token)


def account_route(route, rule):
    agent, model, _ = route.split("/")
    if agent == "claude" and (model == "opus" or model.startswith("claude-opus-")) and rule.get("opus_as"):
        return f"claude/{rule['opus_as']}"
    return route


def _window_families(name):
    """Return the model families a bucket window covers, or None for an account-wide window."""
    if "·" in name:
        group = name.split("·", 1)[0]
    elif ":" in name:
        group = name.split(":", 1)[0]
    elif re.search(r"\bmodels?\b", name, re.IGNORECASE):
        group = name
    else:
        return None
    tokens = {token for token in re.findall(r"[a-z0-9]+", group.casefold()) if token not in _WINDOW_STOPWORDS}
    return frozenset(tokens) or None


def _windows_for_family(windows, family):
    """Return the windows applying to family, and whether any window was scoped to a model family."""
    scoped = False
    matched = []
    for window in windows:
        families = _window_families(window.name)
        if families is None:
            matched.append(window)
        else:
            scoped = True
            if family in families:
                matched.append(window)
    return tuple(matched), scoped


def _availability_blocker(account, route_windows, scoped, now):
    if account.quota_until is not None and now < account.quota_until:
        return "quota hold"
    if any(window.exhausted(now) for window in route_windows):
        return "quota exhausted"
    if account.stale:
        return "usage source unavailable"
    if scoped and not route_windows:
        return "usage source unavailable"
    if not account.available:
        # AccountsStore marks an account unavailable when any window is exhausted;
        # when another family's bucket is what exhausted it, this family is still free.
        if account.reason == "quota exhausted" and any(window.exhausted(now) for window in account.windows):
            return None
        return account.reason or "account unavailable"
    return None


def _session_limit(rule, agent, account_name, family, sessions, family_sessions):
    limit = rule.get("sessions")
    if isinstance(limit, dict):
        cap = next((cap for name, cap in limit.items() if name.casefold() == family), None)
        return family_sessions[agent, account_name, family], cap
    return sessions[agent, account_name], limit


def _pick_account(route, accounts, sessions, family_sessions, limits, now, coder_model):
    agent = route.split("/")[0]
    free = []
    blockers = []
    for account in accounts:
        key = account.key
        if key.agent != agent:
            continue
        rule = limits.get(key.account, {})
        effective = account_route(route, rule)
        if effective.split("/")[1] == coder_model:
            blockers.append("same model as the coder")
            continue
        family = model_family(effective)
        route_windows, scoped = _windows_for_family(account.windows, family)
        blocker = _availability_blocker(account, route_windows, scoped, now)
        if blocker is not None:
            blockers.append(blocker)
            continue
        count, cap = _session_limit(rule, agent, key.account, family, sessions, family_sessions)
        if cap is not None and count >= cap:
            blockers.append("no free sessions")
            continue
        used = max(
            (window.used_percent for window in route_windows
             if window.resets_at is None or now < window.resets_at),
            default=0,
        )
        free.append((count, used, key, effective))
    if free:
        _, _, seat, effective = min(free, key=lambda candidate: candidate[:2])
        return seat, effective, ""
    return None, None, ", ".join(dict.fromkeys(blockers)) or "no configured account"


def pick_from_stores(
    tier, kind, role, machine, accounts_store, project_stores, *,
    now=None, host=None, coder_route=None, override=None,
):
    """Read account availability and leases from the supplied stores, then pick a seat."""
    now = time() if now is None else now
    return pick_seat(
        tier, kind, role, machine["tiers"], accounts_store.list_accounts(now=now),
        (lease for store in project_stores for lease in store.list_leases()), now=now,
        limits=machine["limits"], host=host, coder_route=coder_route, override=override,
    )
