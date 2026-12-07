from datetime import datetime, timezone

from fleet.store.authors import valid_route
from fleet.store.activity import HARNESS_FRESH


def model_drift(leases, now):
    for lease in leases:
        if lease.role not in ("coder", "reviewer") or not valid_route(lease.session.route):
            continue
        harness = lease.harness or {}
        observed = harness.get("observed_at")
        session_model = harness.get("model")
        lease_model = lease.session.route.split("/")[1]
        if (not session_model or session_model == lease_model or observed is None
                or not 0 <= now - observed <= HARNESS_FRESH or harness.get("liveness") != "live"
                or harness.get("connected") is False or harness.get("terminal_state") in ("exited", "released")):
            continue
        at = harness.get("model_since", observed)
        since = datetime.fromtimestamp(at, timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        yield {
            "kind": "model_drift", "repository": lease.repository, "issue": lease.issue,
            "role": lease.role, "tier": lease.session.tier, "condition": f"model_drift:{lease.role}",
            "lease_model": lease_model, "session_model": session_model, "at": at,
            "reason": f"Model drift ({lease.role}) · lease {lease_model}, session {session_model} · since {since}",
        }
