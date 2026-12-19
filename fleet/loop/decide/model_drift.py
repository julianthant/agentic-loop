from datetime import datetime, timezone

from fleet.store.authors import valid_route
from fleet.store.activity import HARNESS_FRESH

REVIEWER_LIMIT = 3


def _observed(lease, now):
    if lease.role not in ("coder", "reviewer") or not valid_route(lease.session.route):
        return None
    harness = lease.harness or {}
    observed = harness.get("observed_at")
    if (not harness.get("model") or observed is None or not 0 <= now - observed <= HARNESS_FRESH
            or harness.get("liveness") != "live" or harness.get("connected") is False
            or harness.get("terminal_state") in ("exited", "released")):
        return None
    return lease.session.route.split("/")[1], harness["model"]


def drifted(lease, now):
    models = _observed(lease, now)
    return models if models and models[0] != models[1] else None


def serving(lease, now):
    models = _observed(lease, now)
    return models[0] if models and models[0] == models[1] else None


def account_of(session):
    return session.host, session.route.split("/")[0], session.account


def unfixable(lease, model, accounts, served=frozenset()):
    if lease.role == "reviewer" and lease.restarts + 1 >= REVIEWER_LIMIT:
        return f"{lease.restarts + 1} reviewers already ran on {(lease.commit or '')[:7]}"
    host, agent, account = current = account_of(lease.session)
    if (current, model) in served:
        return f"{account} serves {model} in another session"
    others = [usage for usage in accounts if (usage.key.host, usage.key.agent) == (host, agent)
              and usage.key.account != account and model not in usage.unserved_models]
    return None if others else f"no other {agent} account serves {model}"


def model_drift(leases, accounts, now, served=frozenset()):
    for lease in leases:
        if not (models := drifted(lease, now)):
            continue
        lease_model, session_model = models
        if (blocked := unfixable(lease, lease_model, accounts, served)) is None:
            continue
        harness = lease.harness
        at = harness.get("model_since", harness["observed_at"])
        since = datetime.fromtimestamp(at, timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        yield {
            "kind": "model_drift", "repository": lease.repository, "issue": lease.issue,
            "role": lease.role, "tier": lease.session.tier, "condition": f"model_drift:{lease.role}",
            "lease_model": lease_model, "session_model": session_model, "at": at,
            "reason": f"Model drift ({lease.role}) · lease {lease_model}, session {session_model} · since {since}"
                      f" · not re-seated: {blocked}",
        }
