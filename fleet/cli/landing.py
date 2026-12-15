import json
import os
import sys
from pathlib import Path

from fleet.cli.force_land import require_operator
from fleet.cli.lease import _issue_number
from fleet.cli.start import add_common
from fleet.loop.run.batch_admission import add_pull
from fleet.store import StoreError, open_project
from fleet.store.landing_batch import landing_status


def add_parser(verbs):
    parser = verbs.add_parser("landing", help="inspect the project landing slot")
    status = parser.add_subparsers(required=True).add_parser("status", help="show saved landing progress")
    source = status.add_mutually_exclusive_group()
    source.add_argument("--db", type=Path)
    source.add_argument("--project", type=Path)
    status.set_defaults(run_control=run)

    batch = verbs.add_parser("batch", help="operator: manage batch membership")
    add = batch.add_subparsers(required=True).add_parser("add-pr", help="queue a reviewed non-ticket pull")
    add.add_argument("pull", type=_issue_number)
    add.add_argument("--repo", required=True)
    add.add_argument("--branch", required=True)
    add.add_argument("--head", required=True)
    add.add_argument("--scope", required=True, action="append", help="allowed pathspec, repeat for each path")
    add_common(add, queue_pull)


def queue_pull(args, controls):
    with open_project(controls.project.database) as store:
        require_operator(store)
        return add_pull(controls, controls.project, store, args.repo, args.pull, args.branch, args.head, args.scope)


def run(args):
    root = args.project or Path(os.environ.get("FLEET_PROJECT") or ".")
    database = args.db or (not args.project and os.environ.get("FLEET_DB")) or root / "roadmap/project.sqlite3"
    try:
        print(json.dumps(landing_status(Path(database)), indent=2))
    except StoreError as error:
        print(f"fleet landing status: {error}", file=sys.stderr)
        return 1
    return 0
