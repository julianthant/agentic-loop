import os
import shlex
import sys
from pathlib import Path
from threading import Event, Thread

from fleet.config.machine import WSL_HOST, config_dir, load_machine
from fleet.config.project import ConfigError, load_project
from fleet.config.roadmap import create_roadmap
from fleet.github.cards import CardWriter
from fleet.orca import Orca
from fleet.store import StoreError
from fleet.store.accounts import AccountsStore, AccountsStoreError
from fleet.tracking.api import Project, make_server
from fleet.tracking.poller import GitHubTransport, Poller
from fleet.tracking.supervise import INTERVAL, Supervisor
from fleet.tracking.supervise.code import (
    CODE_ROOT, CodeTracking, InFlight, checkout_head, exit_when_stale, record_restart, restart_record, started_by_launchd,
)

DRAIN_SECONDS = 10


def add_parser(verbs):
    parser = verbs.add_parser("serve", help="serve GitHub and lease state for project roots")
    parser.add_argument("roots", nargs="+", type=Path, metavar="PROJECT_ROOT")
    parser.add_argument("--bind", default="127.0.0.1", help="IPv4 address to bind")
    parser.add_argument("--port", type=int, default=8790, help="HTTP port")
    parser.add_argument("--host-name", action="append", default=[], help="additional permitted HTTP hostname")
    parser.set_defaults(run_serve=serve)


def projects_at(roots):
    projects = {}
    configs = []
    seen = set()
    for root in roots:
        root = root.resolve()
        config = load_project(root)
        repo = config["repository"]
        if len(repo.split("/")) != 2 or not all(repo.split("/")):
            raise ConfigError("Project repository must be owner/name")
        if repo.casefold() in seen:
            raise ConfigError("Duplicate project repository")
        seen.add(repo.casefold())
        allow_ci_rerun = config.get("allow_ci_rerun", True)
        if type(allow_ci_rerun) is not bool:
            raise ConfigError(f"{root / 'fleet.toml'}: 'allow_ci_rerun' must be a bool")
        configs.append(config)
        projects[repo] = Project(
            create_roadmap(root) / "project.sqlite3", config["board"], config["base_branch"],
            config["task_ci_workflow"], config["release_workflow"], config["staging_branch"],
            config["production_branch"], config.get("pr_ci_workflow"), allow_ci_rerun=allow_ci_rerun,
        )
    return projects, configs


def serve(args):
    launchd = started_by_launchd()
    started = checkout_head(CODE_ROOT)
    directory = config_dir()
    accounts = AccountsStore(directory / "accounts.sqlite3")
    restart = None
    try:
        if launchd and started and accounts.path.is_file():
            restart = restart_record(accounts, started)
        if restart and restart["outcome"] in {"starting", "failed"}:
            return serve_failed_restart(args, accounts, started, restart)
        if restart and restart["outcome"] == "exiting":
            record_restart(accounts, started, "starting")
        token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
        transport = GitHubTransport(token)
        projects, configs = projects_at(args.roots)
        machine = load_machine()
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        poller = Poller(configs, transport)
        tracking = CodeTracking(projects, poller, root=CODE_ROOT, started=started,
                                card_writer=CardWriter(poller.card_field, transport.graphql),
                                accounts_database=accounts.path, restart=restart,
                                test_slot_cap=machine["hosts"].get(WSL_HOST, {}).get("test_slots", 0))
        with make_server((args.bind, args.port), tracking, token=os.environ.get("FLEET_API_TOKEN"),
                         host_names=args.host_name) as server:
            flight = InFlight()
            flight.watch(server)
            tracking.register_projects()
            stop = Event()
            worker = Thread(target=poller.run, args=(stop,), daemon=True)
            roots = [str(root.resolve()) for root in args.roots]
            address = "127.0.0.1" if args.bind == "0.0.0.0" else args.bind
            command = shlex.join(["fleet", "loop", *roots, "--tracking", f"http://{address}:{args.port}"])
            supervisor = Supervisor(tracking.accounts, poller, configs, Orca(timeout=30),
                                    worktree=roots[0], loop_command=command,
                                    on_stale=exit_when_stale(CODE_ROOT, started, flight,
                                                             lambda: Thread(target=server.shutdown).start(),
                                                             launchd=launchd, accounts=accounts))
            supervisor_worker = Thread(target=supervisor.run, args=(stop,), daemon=True)
            worker.start()
            try:
                supervisor_worker.start()
                if restart and restart["outcome"] == "exiting":
                    tracking.restart = record_restart(accounts, started, "started")
                server.serve_forever()
            except KeyboardInterrupt:
                pass
            finally:
                flight.drain(DRAIN_SECONDS)
                stop.set()
                worker.join(timeout=10)
                if supervisor_worker.ident is not None:
                    supervisor_worker.join()
    except Exception as error:
        if restart and restart["outcome"] == "exiting":
            print(f"fleet serve: restart at {started} failed: {error}", file=sys.stderr)
            return serve_failed_restart(args, accounts, started, restart)
        if not isinstance(error, (AccountsStoreError, ConfigError, OSError, StoreError, ValueError, OverflowError)):
            raise
        print(f"fleet serve: {error}", file=sys.stderr)
        return 1
    return 0


def serve_failed_restart(args, accounts, started, restart):
    if restart["outcome"] != "failed":
        error = "Fleet tracking failed to start. See the serve log."
        restart = restart | {"outcome": "failed", "error": error}
        try:
            record_restart(accounts, started, "failed", error=error)
        except AccountsStoreError as failure:
            print(f"fleet serve: could not record the failed restart: {failure}", file=sys.stderr)

    tracking = CodeTracking({}, None, root=CODE_ROOT, started=started, restart=restart)
    with make_server((args.bind, args.port), tracking, token=os.environ.get("FLEET_API_TOKEN"),
                     host_names=args.host_name) as server:
        class StatusOnly(server.RequestHandlerClass):
            def read(self, route, repo, params):
                if route == "status":
                    return super().read(route, repo, params)
                self.write(route, repo, params)

            def write(self, route, repo, params):
                self.send_json({"error": restart["error"]}, 503)

        server.RequestHandlerClass = StatusOnly
        flight = InFlight()
        flight.watch(server)
        step = exit_when_stale(CODE_ROOT, started, flight, server.shutdown, launchd=True, accounts=accounts)
        stop = Event()

        def watch():
            while not stop.wait(INTERVAL):
                try:
                    step()
                except AccountsStoreError as error:
                    print(f"fleet serve: could not record the next restart: {error}", file=sys.stderr)

        worker = Thread(target=watch, daemon=True)
        worker.start()
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            stop.set()
            flight.drain(DRAIN_SECONDS)
            worker.join()
    return 0
