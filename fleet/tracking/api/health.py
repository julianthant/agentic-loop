from time import time

from fleet.accounts.pick import LEASE_DEAD_AGE
from fleet.config.machine import load_machine
from fleet.config.project import ConfigError
from fleet.loop.run.pull_health import blocked_checkouts
from fleet.orca.processes import counts
from fleet.store import StoreError, lease_occupied
from fleet.store.health import account_state, project_state
from fleet.tracking.supervise import LOOP_DOWN_AFTER

from .alerts import alert_checks
from .checks import timestamp
from .state import Tracking

LEVELS = ("healthy", "degraded", "critical")
GROUPS = ("Service", "Loop", "GitHub", "Accounts")
TICKETS = "Tickets"
DATABASE_HELP = "Check file access and free disk space. Verify the backup before any repair."


def check(name, detail, recovery=None, *, critical=False, group="Service"):
    level = "critical" if critical else "degraded" if recovery else "healthy"
    return {"name": name, "group": group, "status": level, "detail": detail, "recovery": recovery}


def report(scope, roadmap_only, rows, projects):
    checks = [row for row in rows if row["group"] != TICKETS]
    return {"scope": scope, "roadmap_only": roadmap_only, "projects": projects, "checks": checks,
            "alerts": [row for row in rows if row["group"] == TICKETS],
            "status": max((row["status"] for row in checks), key=LEVELS.index)}


def service_checks(status, processes, roadmap_only, fleet, now):
    yield check("Roadmap", "Running in Roadmap-only mode" if roadmap_only else "Running", group="Service")
    if processes is None:
        yield check("Processes", "Process list unavailable", "Check permission to run ps on the service host.", group="Service")
    else:
        for verb, name, group in (("serve", "Roadmap servers", "Service"), ("loop", "Fleet loops", "Loop")):
            if verb == "loop" and not fleet:
                continue
            count = processes[verb]
            if count > 1 or (verb == "loop" and count and roadmap_only):
                yield check(name, f"{count} running unexpectedly",
                            "Inspect ps -ax before stopping an extra instance.", critical=True, group=group)
            else:
                yield check(name, f"{count} detected", group=group)
    stale = [f"{repo} {key}" for repo, sources in status["sources"].items()
             for key, sample in sources.items() if sample.get("stale") or sample.get("error")]
    if stale or not status["sources"]:
        yield check("GitHub", "Waiting for fresh data · " + (", ".join(stale) or "no sources"),
                    "Allow the first sync to finish. If still stale, check GitHub access and rate limits.", group="GitHub")
    else:
        yield check("GitHub", "Synced", group="GitHub")
    for key, name in (("rest", "REST"), ("graphql", "GraphQL")):
        budget = status.get(key, {})
        remaining = budget.get("available")
        limited = remaining is None or remaining <= 0 or (budget.get("retry_at") or 0) > now
        yield check(f"GitHub {name}", "Budget unknown" if remaining is None else f"{remaining} points available",
                    "Wait for the GitHub budget to reset, then run roadmap health." if limited else None, group="GitHub")


def loop_checks(loop, roadmap_only, now):
    if roadmap_only:
        yield check("Fleet loop", "Intentionally disabled", group="Loop")
        return
    at = loop.get("checked_at")
    if not timestamp(at) or at > now or now - at > LOOP_DOWN_AFTER:
        yield check("Fleet loop", "Missing or stale heartbeat",
                    "Check the Fleet loop tab in Orca and the service log.", critical=True, group="Loop")
        return
    yield check("Fleet loop", f"{'Paused' if loop.get('paused') else 'Running'} · checked {int(now - at)}s ago", group="Loop")
    if loop.get("config_error"):
        yield check("Loop settings", "Reload failed", "Correct the machine settings and check the next tick.", critical=True, group="Loop")
    if down := loop.get("hosts_down"):
        yield check("Worker hosts", f"{len(down)} unavailable", "Check host connectivity in Orca.", group="Loop")
    if uncertain := loop.get("uncertain_replacements"):
        yield check("Worker ownership", f"{len(uncertain)} unconfirmed replacements",
                    "Verify worker ownership in Orca before retrying.", critical=True, group=TICKETS)
    for held in loop.get("unserved_models") or []:
        yield check("Unserved model", f"{held['agent']} {held['account']} on {held['host']} does not serve {held['model']}: "
                    f"its {held['role']} on #{held['issue']} ran {held['session_model']}",
                    "Fleet skips this account for the model until a session on it runs the model or the hold expires.",
                    group="Accounts")
    if needed := loop.get("handoffs_needed"):
        yield check("Handoffs", f"{needed} choices required", "Choose the workers to hand off in Fleet settings.", group="Accounts")
    for action in loop.get("actions", []):
        if action.get("kind") in ("move", "handoff") and str(action.get("state", "")).startswith("failed"):
            yield check("Handoff", f"{action.get('repository')} #{action.get('issue')} failed",
                        "Inspect the worker and loop log before retrying the handoff.", group=TICKETS)


def pull_checks(records, repositories):
    for row in blocked_checkouts(records, repositories):
        yield check("Checkout pull", f"{row['repository']} {row['branch']} · {row['reason']} · {row['blocked']} checks in a row",
                    "Check that checkout's tracked edits, base branch and remote access. Fleet never cleans it, and "
                    "the next successful pull clears this.", group="Service")


def worker_checks(leases, moves, pending, stuck, usage, machine, scheduling, now):
    live = [lease for lease in leases if not lease.exited]
    expired = [lease for lease in live if not lease_occupied(lease.harness, lease.updated_at, now, LEASE_DEAD_AGE)]
    yield check("Workers", f"{len(live) - len(expired)} active", group="Loop")
    for lease in expired:
        detail = "Handoff overdue" if lease.session.dispatch in moves else "Lease expired"
        yield check(detail, f"{lease.repository} #{lease.issue} · {lease.role}",
                    "Verify the session in Orca before releasing or replacing the worker.", group=TICKETS)
    orphaned = pending.difference(lease.session.dispatch for lease in live)
    if orphaned:
        yield check("Possible orphaned workers", f"{len(orphaned)} old dispatches without leases",
                    "Check the worker list in Orca and reconcile outstanding reservations.", group="Loop")
    if stuck:
        yield check("Stuck tickets", f"{stuck} unresolved alerts", "Review the outstanding decisions in Roadmap.", group=TICKETS)
    if machine is None:
        return
    limits = {key: machine["limits"][key]["sessions"] for key in machine["accounts"] if key != "local_host"}
    capacity = {key: sum(n.values()) if isinstance(n, dict) else n for key, n in limits.items()}
    enabled = {key for key, limit in capacity.items() if limit}
    available = {row.key.account for row in usage if row.available} & enabled
    yield check("Accounts", f"{len(available)} verified available of {len(enabled)} enabled · {sum(capacity.values())} configured slots",
                "Check account limits and refresh usage in Roadmap." if scheduling and not available else None, group="Accounts")


def health(tracking, roadmap_only, *, fleet=True):
    now = time()
    status = Tracking.status(tracking)
    checks = list(service_checks(status, counts(), roadmap_only, fleet, now))
    if hasattr(tracking, "code_root"):
        from fleet.tracking.supervise.code import report as version
        code = version(tracking.code_started, tracking.code_root)
        current = code["started"] and code["head"] and not code["stale"]
        checks.append(check("Code", "Current" if current else "Version differs or is unknown",
                            None if current else "Check the deployment and reload the service.", group="Service"))
    projects = []
    if not fleet:
        return report("roadmap", roadmap_only, checks, projects)
    try:
        machine = load_machine()
        checks.append(check("Configuration", "Loaded", group="Service"))
    except (ConfigError, OSError):
        machine = None
        checks.append(check("Configuration", "Could not load settings",
                            "Check config.toml and worker-settings.json.", critical=True, group="Service"))
    leases, moves = [], set()
    for repo, project in tracking.projects.items():
        try:
            mode, selected, rows, requests = project_state(project.database, machine["accounts"] if machine else {}, now)
            projects.append({"repository": repo, "mode": mode, "selected": selected})
            leases.extend(rows)
            moves.update(requests)
        except StoreError:
            checks.append(check(repo, "Project database unavailable or damaged", DATABASE_HELP, critical=True, group="Service"))
    complete = len(projects) == len(tracking.projects)
    try:
        if tracking.accounts is None:
            raise StoreError("No accounts database")
        loop, usage, stuck, pending, pulls = account_state(tracking.accounts.path, now)
        if complete:
            checks.append(check("Databases", f"{len(projects) + 1} passed SQLite quick checks", group="Service"))
        checks.extend(loop_checks(loop, roadmap_only, now))
        checks.extend([] if roadmap_only else alert_checks(check, tracking.accounts))
        checks.extend([] if roadmap_only else pull_checks(pulls, tracking.projects))
        scheduling = not roadmap_only and not loop.get("paused") and any(p["mode"] == "running" for p in projects)
        if complete:
            checks.extend(worker_checks(leases, moves, pending, stuck, usage, machine, scheduling, now))
    except StoreError:
        checks.append(check("Accounts database", "Unavailable or damaged", DATABASE_HELP, critical=True, group="Service"))
    return report("fleet", roadmap_only, checks, projects)
