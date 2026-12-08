"""Choose seats from account and lease snapshots without probing a provider."""

import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from time import time

from fleet.config.machine import DEFAULT_SESSIONS, DEFAULT_SPLIT
from fleet.store import lease_occupied
from fleet.store.accounts import SIGN_IN_REQUIRED, UNREACHABLE, AccountKey, failure_reason, stale_reason

LEASE_DEAD_AGE = 15 * 60
READ_FAILING_AGE = 10 * 60
WINDOW_NAMES = {"session": "5-hour", "weekly": "weekly"}
LAST_CALL = {"session": 98, "weekly": 98}
WEEK = 7 * 24 * 60 * 60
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
    same_model_fallback: bool = False
    split: tuple[tuple[str, int], ...] = ()
    fill: str | None = None


def pick_seat(
    tier, kind, role, tiers, accounts, leases, *, now, limits=None,
    host=None, coder_route=None, override=None, excluded_models=(), author_models=(), split=None,
):
    """Return a seat, a wait with reasons, or an empty result for UI review."""
    if role not in {"coder", "reviewer", "advisor"}:
        raise ValueError("Seat role must be coder, reviewer or advisor")
    ui = kind.casefold() == "ui"
    if ui and role == "reviewer":
        return SeatPick()
    blocked_models = set(excluded_models)
    author_models = set(author_models)
    if role in {"reviewer", "advisor"}:
        if coder_route is None and not (author_models if role == "reviewer" else blocked_models):
            raise ValueError("Reviewer or advisor seat choice requires the coder route")
        if coder_route is not None:
            (author_models if role == "reviewer" else blocked_models).add(coder_route.split("/")[1])

    if role == "coder" and tier == "top":
        return SeatPick(wait_reasons=("the top tier only advises: no coder starts on it",))
    routes = (override,) if override is not None else tiers.get(tier, ())
    if ui and override is None:
        routes = tuple(route for route in routes if route.startswith("claude/"))
    if not routes:
        reason = "tier has no Claude route" if ui and tier in tiers else "tier has no configured routes"
        return SeatPick(wait_reasons=(reason,))

    live = [lease for lease in leases if lease_occupied(lease.harness, lease.updated_at, now, LEASE_DEAD_AGE)]
    sessions = defaultdict(list)
    for lease in live:
        sessions[lease.session.route.split("/")[0], lease.session.account].append(lease.session.route)
    family_sessions = Counter(
        (lease.session.route.split("/")[0], lease.session.account, model_family(lease.session.route))
        for lease in live
    )
    reached = {(lease.session.route.split("/")[0], lease.session.account) for lease in live
               if lease.session.dispatch == "pending" and lease.started_at == now}
    candidates = [account for account in accounts if host is None or account.key.host == host]
    limits = limits or {}
    eligible = []
    for same_model_fallback in ((False, True) if role == "reviewer" else (False,)):
        reasons = []
        blocked = blocked_models if same_model_fallback else blocked_models | author_models
        for route in routes:
            if ui and not route.startswith("claude/"):
                reasons.append(f"{route}: UI requires a Claude route")
                continue
            seat, effective, note = _pick_account(
                route, candidates, sessions, family_sessions, limits, now, blocked, reached, role == "coder",
            )
            if seat is None:
                reasons.append(f"{route}: {note}")
            elif role == "coder":
                eligible.append((route.split("/")[0], effective, seat, note))
            else:
                return SeatPick(effective, seat, same_model_fallback=same_model_fallback)
    if not eligible:
        return SeatPick(wait_reasons=tuple(reasons))
    loads = coder_split(routes, live, now, split)
    load = dict(loads)
    choice = next((option for option in eligible if option[3]), None)
    if choice is None and tier == "hard":
        choice = next((option for option in eligible if option[0] == "claude"), eligible[0])
    agent, effective, seat, pace = choice or min(eligible, key=lambda option: load[option[0]])
    return SeatPick(effective, seat, split=loads, fill=f"{agent} {pace}" if pace else None)


def coder_split(routes, leases, now, split=None):
    weights = DEFAULT_SPLIT | (split or {})
    load = Counter(weights.get("base", {}))
    for lease in leases:
        if lease_occupied(lease.harness, lease.updated_at, now, LEASE_DEAD_AGE):
            kind = lease.role
            if kind == "coder":
                kind = lease.session.tier if lease.session.tier in ("hard", "top") else "normal"
            load[lease.session.route.split("/")[0]] += weights.get(kind, 1)
    return tuple((agent, load[agent]) for agent in dict.fromkeys(route.split("/")[0] for route in routes))


def fill_pace(account, rule, family, now):
    if "fill_weekly_by" not in rule or over_threshold(account, rule.get("one_session"), now, family):
        return None
    day = date.fromisoformat(str(rule["fill_weekly_by"])) + timedelta(days=1)
    end = datetime(day.year, day.month, day.day, tzinfo=UTC).timestamp()
    paces = []
    for window in _windows_for_family(account.windows, family)[0]:
        if window_kind(window.name) != "weekly" or window.resets_at is None or not now < min(end, window.resets_at):
            continue
        start = window.resets_at - WEEK
        pace = 100 * (now - start) / (min(end, window.resets_at) - start)
        if window.used_percent >= pace:
            return None
        paces.append((window.used_percent, pace))
    return "weekly {:g}% of {:.0f}% pace".format(*max(paces)) if paces else None


def fill_notes(routes, accounts, limits, now):
    notes = []
    for route in routes:
        for account in accounts:
            if account.key.agent != route.split("/")[0]:
                continue
            rule = limits.get(account.key.account, {})
            if pace := fill_pace(account, rule, model_family(account_route(route, rule)), now):
                notes.append(f"{account.key.agent} {pace}")
    return tuple(dict.fromkeys(notes))


def account_limit(account, route, now):
    """Why a lease's account is at its limit for the route's model family (a hold or a 100% window), or None."""
    if account.reason == SIGN_IN_REQUIRED:
        return SIGN_IN_REQUIRED
    if account.quota_until is not None and now < account.quota_until:
        return "quota hold"
    windows = _windows_for_family(account.windows, model_family(route))[0]
    return next((f"{window.name} {window.used_percent:g}%" for window in windows if window.exhausted(now)), None)


def zero_sessions(rule, route):
    """Whether an account's limit rule allows the route's model family no sessions at all."""
    limit = rule.get("sessions")
    if isinstance(limit, dict):
        family = model_family(account_route(route, rule))
        return next((cap for name, cap in limit.items() if name.casefold() == family), 0) == 0
    return limit == 0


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
    if account.reason in (SIGN_IN_REQUIRED, UNREACHABLE):
        return account.reason
    if account.quota_until is not None and now < account.quota_until:
        return "quota hold"
    if account.failure is not None:
        return failure_reason(account.failure)
    if any(window.exhausted(now) for window in route_windows):
        return "quota exhausted"
    fresh_at = account.fresh_at(now, route_windows)
    idle_expired = account.confirmed_at is not None and fresh_at != account.confirmed_at
    if not idle_expired and fresh_at is not None and now - fresh_at > READ_FAILING_AGE:
        return f"usage read failing: {int((now - fresh_at) // 60)}m"
    if not account.current(now, route_windows):
        return stale_reason(fresh_at, now)
    if scoped and not route_windows:
        return "usage source unavailable"
    if not account.available:
        if account.reason == "quota exhausted" and any(window.exhausted(now) for window in account.windows):
            return None
        return account.reason or "account unavailable"
    return None


def _session_limit(rule, agent, account_name, family, sessions, family_sessions):
    limit = rule.get("sessions", DEFAULT_SESSIONS)
    if isinstance(limit, dict):
        cap = next((cap for name, cap in limit.items() if name.casefold() == family), 0)
        return family_sessions[agent, account_name, family], cap
    return len(sessions[agent, account_name]), limit


def _pick_account(route, accounts, sessions, family_sessions, limits, now, blocked_models, reached, fill=False):
    agent = route.split("/")[0]
    free = []
    blockers = []
    for account in accounts:
        key = account.key
        if key.agent != agent:
            continue
        rule = limits.get(key.account, {})
        effective = account_route(route, rule)
        if effective.split("/")[1] in blocked_models:
            blockers.append("same model as the coder")
            continue
        family = model_family(effective)
        route_windows, scoped = _windows_for_family(account.windows, family)
        blocker = _availability_blocker(account, route_windows, scoped, now)
        if blocker is not None:
            blockers.append(blocker)
            continue
        held = sessions[agent, key.account]
        count = len(held)
        model = effective.split("/")[1]
        if tripped := over_threshold(account, rule.get("stop"), now, family):
            blockers.append(f"{key.account}: stopped at {tripped}")
            continue
        if tripped := over_threshold(account, rule.get("model_stop", {}).get(model), now, family):
            blockers.append(f"{key.account}: {model} stopped at {tripped}")
            continue
        if family_sessions[agent, key.account, family] and (
                tripped := over_threshold(account, rule.get("one_session"), now, family)):
            blockers.append(f"{key.account}: one session at {tripped}")
            continue
        count, cap = _session_limit(rule, agent, key.account, family, sessions, family_sessions)
        if count >= cap:
            blockers.append("no free sessions")
            continue
        weights = rule.get("weights", {})
        if "capacity" in rule and sum(_weight(weights, r) for r in (*held, effective)) > rule["capacity"]:
            blockers.append(f"{key.account}: capacity {rule['capacity']} used")
            continue
        used = max(
            (window.used_percent for window in route_windows
             if window.resets_at is None or now < window.resets_at),
            default=0,
        )
        pace = fill_pace(account, rule, family, now) if fill else None
        free.append((pace is None, (agent, key.account) in reached, count, used, key, effective, pace))
    if free:
        *_, seat, effective, pace = min(free, key=_spread_order)
        return seat, effective, pace
    return None, None, ", ".join(dict.fromkeys(blockers)) or "no configured account"


def seat_blocker(account, route, occupied, limits, now):
    sessions, family_sessions = defaultdict(list), Counter()
    for agent, name, held in occupied:
        sessions[agent, name].append(held)
        family_sessions[agent, name, model_family(held)] += 1
    seat, _, blockers = _pick_account(route, [account], sessions, family_sessions, limits or {}, now, set(), set())
    return None if seat else blockers


def _spread_order(candidate):
    unpaced, reached, count, used = candidate[:4]
    return unpaced, reached, (count + 1) / max(100 - used, 1), count, used


def _weight(weights, route):
    return weights.get(route.split("/", 1)[1], 1)


def window_kind(name):
    """session for a 5-hour window and weekly for a weekly one, read from a bucket's period too, else None."""
    if name in WINDOW_NAMES:
        return name
    period = name.casefold()
    if "week" in period:
        return "weekly"
    return "session" if re.search(r"\b(five|5)[\s-]*h", period) else None


def over_threshold(account, thresholds, now, family=None):
    """The first live usage window at or over `<window>`, or over `<window>_above`, as text, or None; with a
    model family, only the windows that apply to its routes."""
    thresholds = thresholds or {}
    windows = account.windows if family is None else _windows_for_family(account.windows, family)[0]
    for window in windows:
        kind = window_kind(window.name)
        if kind is None or window.resets_at is not None and now >= window.resets_at:
            continue
        name, used = WINDOW_NAMES.get(window.name, window.name), window.used_percent
        at, above = thresholds.get(kind), thresholds.get(f"{kind}_above")
        if at is not None and used >= at:
            return f"{name} {used:g}% >= {at:g}%"
        if above is not None and used > above:
            return f"{name} {used:g}% > {above:g}%"
    return None


def extra_sessions(accounts, leases, limits, now):
    """Accounts over their one-session threshold; every live lease on them but the oldest whose model family's
    windows are over it, with the reason; and the oldest, with the window, once its windows reach 98%."""
    by_seat, over = {}, {}
    for account in accounts:
        seat = (account.key.agent, account.key.account)
        by_seat.setdefault(seat, account)
        if tripped := over_threshold(account, limits.get(account.key.account, {}).get("one_session"), now):
            over.setdefault(seat, tripped)
    live = sorted((lease for lease in leases if lease_occupied(lease.harness, lease.updated_at, now, LEASE_DEAD_AGE)),
                  key=lambda lease: (lease.started_at, lease.issue, lease.role))
    kept, moves, last = set(), [], []
    for lease in live:
        seat = (lease.session.route.split("/")[0], lease.session.account)
        if seat not in over:
            continue
        family = model_family(lease.session.route)
        tripped = over_threshold(by_seat[seat], limits.get(seat[1], {}).get("one_session"), now, family)
        if tripped and (seat, family) not in kept:
            kept.add((seat, family))
            if near := over_threshold(by_seat[seat], LAST_CALL, now, family):
                last.append((lease, f"{seat[1]}: {near}"))
        elif tripped:
            moves.append((lease, f"{seat[1]}: one session at {tripped}"))
    return over, moves, last


def pick_from_stores(
    tier, kind, role, machine, accounts_store, project_stores, *,
    now=None, host=None, coder_route=None, override=None,
):
    """Pick a seat from the stores' last usage reading and leases; callers read usage first."""
    now = time() if now is None else now
    return pick_seat(
        tier, kind, role, machine["tiers"], accounts_store.list_accounts(now=now),
        (lease for store in project_stores for lease in store.list_leases()), now=now,
        limits=machine["limits"], host=host, coder_route=coder_route, override=override, split=machine.get("split"),
    )
