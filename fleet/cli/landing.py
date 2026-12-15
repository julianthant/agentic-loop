import json
import os
import sys
from pathlib import Path

from fleet.store import StoreError
from fleet.store.landing_batch import landing_status


def add_parser(verbs):
    parser = verbs.add_parser("landing", help="inspect the project landing slot")
    status = parser.add_subparsers(required=True).add_parser("status", help="show saved landing progress")
    source = status.add_mutually_exclusive_group()
    source.add_argument("--db", type=Path)
    source.add_argument("--project", type=Path)
    status.set_defaults(run_control=run)


def run(args):
    root = args.project or Path(os.environ.get("FLEET_PROJECT") or ".")
    database = args.db or (not args.project and os.environ.get("FLEET_DB")) or root / "roadmap/project.sqlite3"
    try:
        print(json.dumps(landing_status(Path(database)), indent=2))
    except StoreError as error:
        print(f"fleet landing status: {error}", file=sys.stderr)
        return 1
    return 0
