import os
import sys
from contextlib import ExitStack
from pathlib import Path
from threading import Event, Thread

from fleet.config.machine import WSL_HOST, config_dir, load_machine, orca_target
from fleet.config.project import ConfigError, auto_select, check_landing_owners, load_project, ui_review
from fleet.config.roadmap import create_roadmap
from fleet.loop.run import Loop, Project
from fleet.loop.run.binding import bind
from fleet.loop.run.inputs import TrackingClient
from fleet.loop.run.landing_switch import own_landings
from fleet.loop.run.log import LoopLog
from fleet.orca import Orca, OrcaError
from fleet.orca.launch import LOCAL_EXECUTION_HOST
from fleet.store.seat_schema import backfill_execution_host
from fleet.store import StoreError
from fleet.store.landing_batch import landing_status
from fleet.store.landing_mode import switched
from fleet.store.accounts import AccountsStore, AccountsStoreError
from fleet.tracking.supervise.code import CODE_ROOT, checkout_head, record_loop_start, stale_loop_notice

TAB_TITLE = "fleet loop"
STALE_CHECK_SECONDS = 60


def add_parser(verbs):
    parser = verbs.add_parser("loop", help="check every minute and start, prompt and restart workers")
    parser.add_argument("roots", nargs="+", type=Path, metavar="PROJECT_ROOT")
    parser.add_argument("--tracking", default="http://127.0.0.1:8790", help="tracking service URL")
    parser.add_argument("--paused", action="store_true", help="check without starting, restarting or prompting")
    parser.set_defaults(run_loop=run)


def projects_at(roots, machine):
    local_host = machine["accounts"].get("local_host", "local")
    known_hosts = {local_host, WSL_HOST, *machine["hosts"]}
    projects, configs = [], []
    for root in roots:
        root = root.resolve()
        config = load_saved_project(root, known_hosts=known_hosts)
        configs.append(config)
        hosts = {name: str(root) if name == local_host else host["checkout"]
                 for name, host in config["hosts"].items() if name != WSL_HOST}
        projects.append(Project(config["repository"], root, create_roadmap(root) / "project.sqlite3",
                                config["base_branch"], hosts, config.get("work_dir"), auto_select=auto_select(config),
                                ui_review=ui_review(config)))
    check_landing_owners(configs)
    return projects


def saved_landing(database):
    try:
        view = landing_status(database)
    except StoreError as error:
        raise ConfigError(f"could not read the saved landing mode in {database}: {error}") from error
    saved = view.get("landing") or {}
    if view["generation"] is not None and (saved.get("mode") != "batch" or saved["repository"] != view.get("repository")):
        raise ConfigError(f"batch generation {view['generation']} is active in {database} without its saved batch mode. "
                          "Restore that record first")
    return saved


def load_saved_project(root, *, known_hosts=None):
    saved = saved_landing(root / "roadmap" / "project.sqlite3")
    return load_project(root, known_hosts=known_hosts,
                        saved_batch=saved["settings"] if saved.get("mode") == "batch" else None)


def check_saved_owners(projects):
    for project in projects:
        saved = saved_landing(project.database)
        if saved and switched(saved) and saved["repository"] != project.repository:
            raise ConfigError(f"landing is saved for {saved['repository']}, not {project.repository}. "
                              "Restore that repository name in fleet.toml, then return it to serial before renaming")
        if saved.get("mode") == "batch" and saved.get("base") != project.base_branch:
            raise ConfigError(f"batch landing of {project.repository} is saved for base branch {saved.get('base')}, not "
                              f"{project.base_branch}. Restore it in fleet.toml, then return to serial before changing it")


def watch_code(root, started, stop, log):
    while not stop.wait(STALE_CHECK_SECONDS):
        if stale_loop_notice(root, started, log):
            return


def run(args):
    with ExitStack() as owned:
        return run_owned(args, owned)


def run_owned(args, owned):
    started = checkout_head(CODE_ROOT)
    directory = config_dir()
    log = LoopLog(directory)
    try:
        machine = load_machine()
        local_host = machine["accounts"].get("local_host", "local")
        projects = projects_at(args.roots, machine)
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    except (ConfigError, OSError) as error:
        log(f"fleet loop: {error}", file=sys.stderr)
        return 1
    handle = os.environ.get("ORCA_TERMINAL_HANDLE")
    if not handle:
        log("fleet loop: start the loop in an Orca terminal", file=sys.stderr)
        return 1
    local = Orca(environment="local")
    targets = {name: orca_target(machine, name) for project in projects for name in project.hosts}
    orcas = {name: Orca(**target) for name, target in targets.items() if name != local_host}
    orcas[local_host] = local
    accounts = AccountsStore(directory / "accounts.sqlite3")

    def validate():
        projects_at(args.roots, machine)
        check_saved_owners(projects)

    try:
        owned.enter_context(own_landings(projects, validate))
    except (ConfigError, OSError) as error:
        log(f"fleet loop: {error}", file=sys.stderr)
        return 1
    try:
        accounts.reservations(backfill_execution_host, local_host, LOCAL_EXECUTION_HOST)
        run_id = bind(local, handle, accounts)
    except (AccountsStoreError, OrcaError, OSError, ValueError) as error:
        log(f"fleet loop: could not bind its Run: {error}", file=sys.stderr)
        return 1
    try:
        local.rename_tab(handle, TAB_TITLE)
    except OrcaError as error:
        log(f"fleet loop: could not title the tab: {error}", file=sys.stderr)

    def read_machine():
        current = load_machine()
        if (current["accounts"].get("local_host", "local") != local_host
                or any(orca_target(current, name) != target for name, target in targets.items())):
            raise ConfigError("changing the loop's bound hosts requires a restart")
        return current

    loop = Loop(projects, TrackingClient(args.tracking, os.environ.get("FLEET_API_TOKEN")), orcas,
                accounts, machine, run=run_id, paused=args.paused, log=log, read_machine=read_machine,
                log_actions=log.actions)
    stop = Event()
    try:
        record_loop_start(accounts, CODE_ROOT, started)
    except (AccountsStoreError, ValueError) as error:
        print(f"fleet loop: could not record its commit: {error}", file=sys.stderr)
    Thread(target=watch_code, args=(CODE_ROOT, started, stop, log), daemon=True).start()
    try:
        loop.run(stop)
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
    return 0
