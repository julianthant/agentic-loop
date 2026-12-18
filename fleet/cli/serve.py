import os
import shlex
import sys
from hashlib import sha256
from pathlib import Path
from threading import Event, Thread
from time import sleep, time

from fleet.cli.loop import load_saved_project
from fleet.config.machine import config_dir, load_machine
from fleet.config.project import ConfigError, ui_review
from fleet.config.roadmap import create_roadmap
from fleet.github.cards import CardWriter
from fleet.orca import Orca
from fleet.store import StoreError, open_project
from fleet.store.accounts import AccountsStore, AccountsStoreError
from fleet.tracking.api import Project, make_server
from fleet.tracking.poller import GitHubTransport, Poller
from fleet.tracking.supervise import INTERVAL, Supervisor
from fleet.tracking.supervise.code import (
    CODE_ROOT, CodeTracking, InFlight, checkout_head, exit_when_stale, failed_start, report, restart_record,
    retry_waiting, started_by_launchd, started_fields, update_restart, wake_after_failures, wake_pending,
)
from fleet.tracking.supervise.page import existing_page, prepare_page
from fleet.tracking.supervise.watchdog import BOUND, Watchdog, status_probe

DRAIN_SECONDS = 10
PENDING = {"exiting", "starting", "failed"}
RECEIPT_FIELDS = ("target", "outcome", "error", "attempts", "retry_at", "woken", "wake_round", "wake_target")


def add_parser(verbs):
    parser = verbs.add_parser("serve", help="serve GitHub and lease state for project roots")
    parser.add_argument("roots", nargs="+", type=Path, metavar="PROJECT_ROOT")
    parser.add_argument("--bind", default="127.0.0.1", help="IPv4 address to bind")
    parser.add_argument("--port", type=int, default=8790, help="HTTP port")
    parser.add_argument("--host-name", action="append", default=[], help="additional permitted HTTP hostname")
    parser.add_argument("--roadmap-only", action="store_true", help="serve tracking and settings without running the scheduler")
    parser.set_defaults(run_serve=serve)


def projects_at(roots):
    projects = {}
    configs = []
    seen = set()
    for root in roots:
        root = root.resolve()
        config = load_saved_project(root)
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
            hosts=tuple(config["hosts"]), ui_review=ui_review(config),
        )
    return projects, configs


def load_restart(accounts, started):
    if not (started and accounts.path.is_file()):
        return None
    while True:
        try:
            return restart_record(accounts, started)
        except AccountsStoreError as error:
            print(f"fleet serve: could not read the restart receipt: {error}", file=sys.stderr)
            sleep(0.05)


def same_receipt(stored, intended):
    return bool(stored) and all(stored.get(key) == intended.get(key) for key in RECEIPT_FIELDS)


def record_started(accounts, restart):
    intended = restart | started_fields(restart)
    while True:
        try:
            written = update_restart(accounts, intended)
        except AccountsStoreError as error:
            print(f"fleet serve: could not record the started restart: {error}", file=sys.stderr)
            sleep(0.05)
            continue
        if same_receipt(written, intended):
            return written
        intended = intended | {"checked_at": written["checked_at"]}


def run_watch(stop, *parts):
    def watch():
        while not stop.wait(INTERVAL):
            for part in parts:
                try:
                    part()
                except Exception as error:
                    print(f"fleet serve: could not {part.__name__} the failed restart: {error}", file=sys.stderr)

    worker = Thread(target=watch, daemon=True)
    worker.start()
    return worker


def serve(args, *, clock=time):
    launchd = started_by_launchd() and not args.roadmap_only
    started = checkout_head(CODE_ROOT)
    directory = config_dir()
    accounts = AccountsStore(directory / "accounts.sqlite3")
    restart = None
    try:
        if launchd:
            restart = load_restart(accounts, started)
        if retry_waiting(restart, clock()):
            return serve_failed_restart(args, accounts, started, restart, clock)
        if restart and restart["outcome"] == "starting":
            raise RuntimeError("the previous start exited before it finished")
        if restart and restart["outcome"] in PENDING:
            restart = update_restart(accounts, restart, outcome="starting") | {"outcome": restart["outcome"]}
        token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
        try:
            transport = GitHubTransport(token)
        except ValueError as error:
            cause = os.environ.get("FLEET_TOKEN_ERROR") or "GH_TOKEN and GITHUB_TOKEN are empty"
            raise ValueError(f"{error}: {cause}") from None
        projects, configs = projects_at(args.roots)
        machine = load_machine()
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        poller = Poller(configs, transport, hourly_limits=machine.get("hourly_limits"))
        tracking = CodeTracking(projects, poller, root=CODE_ROOT, started=started,
                                card_writer=None if args.roadmap_only else CardWriter(poller.card_field, transport.graphql),
                                accounts_database=accounts.path, restart=restart)
        page = prepare_page(CODE_ROOT)
        api_token = os.environ.get("FLEET_API_TOKEN")
        digest = os.environ.get("FLEET_OPERATOR_TOKEN_SHA256")
        if api_token and digest == sha256(api_token.encode()).hexdigest():
            digest = None
        with make_server((args.bind, args.port), tracking, token=api_token, operator_digest=digest,
                         host_names=args.host_name, page=page, roadmap_only=args.roadmap_only) as server:
            flight = InFlight()
            flight.watch(server)
            tracking.register_projects()
            for project in projects.values():
                with open_project(project.database) as store:
                    store.set_operator_digest(digest)
            stop = Event()
            worker = Thread(target=poller.run, args=(stop,), daemon=True)
            roots = [str(root.resolve()) for root in args.roots]
            address = "127.0.0.1" if args.bind == "0.0.0.0" else args.bind
            command = shlex.join(["fleet", "loop", *roots, "--tracking", f"http://{address}:{args.port}"])
            stale = exit_when_stale(CODE_ROOT, started, flight, lambda: Thread(target=server.shutdown).start(),
                                     launchd=launchd, accounts=accounts)
            supervisor = Supervisor(tracking.accounts, poller, configs, Orca(timeout=30),
                                    worktree=roots[0], loop_command=command, on_stale=stale)
            supervisor_worker = Thread(target=supervisor.run, args=(stop,), daemon=True)
            watching = Event()
            probe = status_probe(address, server.server_port, os.environ.get("FLEET_API_TOKEN"), BOUND,
                                 server_name=args.bind)
            watchdog = Thread(target=Watchdog(probe).run, args=(watching,), daemon=True)
            watch = None
            worker.start()

            def deliver():
                if wake_pending(tracking.restart):
                    tracking.restart = wake_after_failures(Orca(timeout=30), accounts, tracking.restart)

            try:
                if not args.roadmap_only:
                    supervisor_worker.start()
                watchdog.start()
                if restart and restart["outcome"] in PENDING:
                    tracking.restart = record_started(accounts, restart)
                if wake_pending(tracking.restart):
                    watch = run_watch(stop, deliver, stale)
                server.serve_forever()
            except KeyboardInterrupt:
                pass
            finally:
                watching.set()
                if watchdog.ident is not None:
                    watchdog.join()
                flight.drain(DRAIN_SECONDS)
                stop.set()
                worker.join(timeout=10)
                if watch is not None:
                    watch.join()
                if supervisor_worker.ident is not None:
                    supervisor_worker.join()
    except Exception as error:
        if restart and restart["outcome"] in PENDING:
            print(f"fleet serve: restart at {started} failed: {error}", file=sys.stderr)
            return serve_failed_restart(args, accounts, started, failed_start(restart, error, now=clock()), clock)
        if not isinstance(error, (AccountsStoreError, ConfigError, OSError, StoreError, ValueError, OverflowError)):
            raise
        print(f"fleet serve: {error}", file=sys.stderr)
        return 1
    return 0


def serve_failed_restart(args, accounts, started, restart, clock):
    tracking = CodeTracking({}, None, root=CODE_ROOT, started=started, restart=restart)

    def persist():
        intended = tracking.restart
        try:
            stored = restart_record(accounts, started)
            if same_receipt(stored, intended):
                return
            base = intended["checked_at"]
            if stored and stored["checked_at"] >= base:
                base = stored["checked_at"]
            written = update_restart(accounts, intended | {"checked_at": base})
        except AccountsStoreError as failure:
            print(f"fleet serve: could not record the failed restart: {failure}", file=sys.stderr)
            return
        if same_receipt(written, intended):
            tracking.restart = written

    persist()
    with make_server((args.bind, args.port), tracking, token=os.environ.get("FLEET_API_TOKEN"),
                     host_names=args.host_name, page=existing_page(CODE_ROOT)) as server:
        class StatusOnly(server.RequestHandlerClass):
            def read(self, route, repo, params):
                if route == "status":
                    return super().read(route, repo, params)
                self.write(route, repo, params)

            def write(self, route, repo, params):
                self.send_json({"error": tracking.restart["error"]}, 503)

        server.RequestHandlerClass = StatusOnly
        flight = InFlight()
        flight.watch(server)
        step = exit_when_stale(CODE_ROOT, started, flight, server.shutdown, launchd=True, accounts=accounts)
        stop = Event()

        def wake():
            tracking.restart = wake_after_failures(Orca(timeout=30), accounts, tracking.restart)

        def exit_when_due():
            try:
                stored = restart_record(accounts, started)
            except AccountsStoreError:
                return
            if (same_receipt(stored, tracking.restart) and clock() >= tracking.restart["retry_at"]
                    and not report(started, CODE_ROOT)["stale"] and flight.close_if_idle(lambda: True)):
                print("fleet serve: exiting for launchd to try the start again", file=sys.stderr)
                server.shutdown()

        worker = run_watch(stop, wake, persist, step, exit_when_due)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            stop.set()
            flight.drain(DRAIN_SECONDS)
            worker.join()
    return 0
