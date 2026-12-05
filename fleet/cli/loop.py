"""Run the fleet loop in the current tab for the given project checkouts."""

import os
import sys
from pathlib import Path
from threading import Event

from fleet.config.machine import config_dir, load_machine
from fleet.config.project import ConfigError, load_project
from fleet.config.roadmap import create_roadmap
from fleet.loop.run import Loop, Project
from fleet.loop.run.inputs import TrackingClient
from fleet.orca import Orca, OrcaError
from fleet.store.accounts import AccountsStore

TAB_TITLE = "fleet loop"


def add_parser(verbs):
    parser = verbs.add_parser("loop", help="check every minute and start, prompt and restart workers")
    parser.add_argument("roots", nargs="+", type=Path, metavar="PROJECT_ROOT")
    parser.add_argument("--tracking", default="http://127.0.0.1:8790", help="tracking service URL")
    parser.set_defaults(run_loop=run)


def projects_at(roots, local_host):
    projects = []
    for root in roots:
        root = root.resolve()
        config = load_project(root)
        # shortcut: a remote checkout is passed as written; Orca must resolve a path relative to that host's home.
        hosts = {name: str(root) if name == local_host else host["checkout"]
                 for name, host in config["hosts"].items()}
        projects.append(Project(config["repository"], root, create_roadmap(root) / "project.sqlite3",
                                config["base_branch"], hosts))
    return projects


def run(args):
    try:
        machine = load_machine()
        local_host = machine["accounts"].get("local_host", "local")
        projects = projects_at(args.roots, local_host)
        directory = config_dir()
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    except (ConfigError, OSError) as error:
        print(f"fleet loop: {error}", file=sys.stderr)
        return 1
    orcas = {name: Orca(environment=None if name == local_host else name)
             for project in projects for name in project.hosts}
    handle = os.environ.get("ORCA_TERMINAL_HANDLE")
    if handle and local_host in orcas:
        try:
            orcas[local_host].rename_tab(handle, TAB_TITLE)
        except OrcaError as error:
            print(f"fleet loop: could not title the tab: {error}", file=sys.stderr)
    loop = Loop(projects, TrackingClient(args.tracking, os.environ.get("FLEET_API_TOKEN")), orcas,
                AccountsStore(directory / "accounts.sqlite3"), machine)
    try:
        loop.run(Event())
    except KeyboardInterrupt:
        pass
    return 0
