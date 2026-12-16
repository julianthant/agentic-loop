import os
import sys
import time
from functools import partial
from types import SimpleNamespace

from fleet.cli.ticket import tracked_project
from fleet.config.machine import load_machine
from fleet.github.cards import migrate_status
from fleet.github.client import GitHub
from fleet.loop.run.board import apply_changes, changes, host_names, reviewed_commit, under_review, worker_live
from fleet.loop.run.inputs import TrackingClient, TrackingError, read_ticket


def add_parser(verbs):
    cards = verbs.add_parser("cards", help="maintain project cards")
    migrate = cards.add_subparsers(required=True).add_parser("migrate", help="sync open cards and replace later with held")
    migrate.add_argument("--project", required=True)
    migrate.set_defaults(run_control=run)


def run(args):
    try:
        entry = tracked_project(args.project)
        repo = entry["repository"]
        machine = load_machine()
        hosts = host_names(machine, entry.get("hosts", ()))
        tracking = TrackingClient(os.environ.get("FLEET_API_URL", "http://127.0.0.1:8790"),
                                  os.environ.get("FLEET_API_TOKEN"))
        rows = tracking.issues(repo)
        if migrate_status(GitHub(), repo, entry["board"]):
            print("Status: In Progress → Active")
    except (OSError, ValueError, RuntimeError) as error:
        print(f"fleet cards migrate: {error}", file=sys.stderr)
        return 1
    failed = False
    for row in rows:
        if row.get("state") != "open":
            continue
        number = row["number"]
        try:
            if row.get("card") is None:
                raise TrackingError("no active project card")
            ticket, _ = read_ticket(row, machine["tiers"])
            now = time.time()
            leases = row.get("leases") or []
            live = any(worker_live(lease["role"], lease.get("harness"), now) for lease in leases)
            commit = next((lease.get("commit") for lease in leases if reviewed_commit(
                lease["role"], lease.get("stage"), lease.get("commit"), lease.get("harness"), now)), None)
            state = row.get("round") or {}
            status, add, remove = changes(ticket, row, SimpleNamespace(state=state.get("state"), blocked=state.get("blocked")),
                                          live, hosts, machine["tiers"], migrate=True,
                                          reviewing=partial(under_review, tracking, repo, row, commit))
            if status or add or remove:
                added, removed = apply_changes(tracking, repo, number, status, add, remove)
                edits = [status] if status else []
                edits.extend("+" + name for name in sorted(added))
                edits.extend("-" + name for name in sorted(removed))
                if edits:
                    print(f"#{number} {' '.join(edits)}")
        except (OSError, ValueError, RuntimeError, KeyError, TypeError) as error:
            failed = True
            print(f"fleet cards migrate: #{number}: {error}", file=sys.stderr)
    return int(failed)
