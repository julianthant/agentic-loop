import json
import os
import sys
from pathlib import Path

from fleet.cli.force_land import require_operator
from fleet.cli.lease import _issue_number
from fleet.cli.loop import check_saved_owners
from fleet.cli.start import Refused, add_common
from fleet.loop.run import landing_switch
from fleet.loop.run.batch_admission import add_pull
from fleet.store import StoreError, open_project
from fleet.store.landing_batch import landing_status


def add_parser(verbs):
    parser = verbs.add_parser("landing", help="inspect the project landing slot")
    actions = parser.add_subparsers(required=True)
    status = actions.add_parser("status", help="show saved landing progress")
    source = status.add_mutually_exclusive_group()
    source.add_argument("--db", type=Path)
    source.add_argument("--project", type=Path)
    status.set_defaults(run_control=run)
    drain = actions.add_parser("drain", help="operator: finish active landing work and start none")
    drain.add_argument("--abandon", type=_issue_number, metavar="GENERATION", help="close this unmerged batch")
    switch = actions.add_parser("switch", help="operator: change the landing mode after a drain")
    switch.add_argument("mode", choices=("serial", "batch"))
    switch.add_argument("--head", help="reviewed head that carries the new settings")
    switch.add_argument("--cutover", type=_issue_number, metavar="ISSUE", help="ticket that owns --head")
    switch.add_argument("--with", dest="others", type=_issue_number, action="append", default=[], metavar="ISSUE",
                        help="another ticket for the first batch, repeat for each")
    for verb, action in ((drain, start_drain), (switch, change_mode)):
        add_common(verb, action)
        verb.set_defaults(operator_shell=True)

    batch = verbs.add_parser("batch", help="operator: manage batch membership")
    add = batch.add_subparsers(required=True).add_parser("add-pr", help="queue a reviewed non-ticket pull")
    add.add_argument("pull", type=_issue_number)
    add.add_argument("--repo", required=True)
    add.add_argument("--branch", required=True)
    add.add_argument("--head", required=True)
    add.add_argument("--scope", required=True, action="append", help="allowed pathspec, repeat for each path")
    add_common(add, queue_pull)


def require_paused(controls):
    with open_project(controls.project.database) as store:
        require_operator(store)
    checked = controls.accounts.check_state("loop")["result"] or {}
    if not controls.machine["paused"] or checked.get("paused") is not True:
        raise Refused("set loop.paused = true in the machine config and wait for the next loop check")


def start_drain(args, controls):
    require_paused(controls)
    with landing_switch.owners_lock():
        require_only_lander(controls)
        return landing_switch.drain(controls.project, abandon=args.abandon)


def require_only_lander(controls):
    if not landing_switch.lands_alone(controls.project):
        raise Refused("this checkout must be the only project the running loop lands for its repository, with the repository "
                      "name and base branch it started with. Fix the loop's project roots or fleet.toml, or restart it")
    check_saved_owners([controls.project])


def change_mode(args, controls):
    require_paused(controls)
    with landing_switch.owners_lock():
        require_only_lander(controls)
        return landing_switch.switch(controls.project, args.mode, head=args.head, cutover=args.cutover, others=args.others)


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
