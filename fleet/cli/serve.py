import os
import shlex
import sys
from pathlib import Path
from threading import Event, Lock, Thread
from time import time

from fleet.config.machine import config_dir, load_machine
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
    CODE_ROOT, CodeTracking, InFlight, RestartReceipt, checkout_head, exit_when_stale, failed_start,
    report, started_by_launchd, wake_after_retries,
)

DRAIN_SECONDS = 10
FIRST_READ_SECONDS = 20
FIRST_READ_STEP = 0.05
PENDING = {"exiting", "retrying", "starting"}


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


def serve(args, *, clock=time):
    launchd = started_by_launchd()
    started = checkout_head(CODE_ROOT)
    directory = config_dir()
    accounts = AccountsStore(directory / "accounts.sqlite3")
    receipt = restart = None
    binding = False
    try:
        if launchd and started:
            receipt = RestartReceipt(accounts, started, clock)
            restart = receipt.load()
        if restart and restart["outcome"] in ("failed", "unknown"):
            return serve_failed_restart(args, receipt)
        if restart and restart["outcome"] == "starting" and restart["retry_at"] is None:
            died = RuntimeError("the previous start exited before it finished")
            receipt.save(**failed_start(restart, died, permanent=False, now=clock()))
            return serve_failed_restart(args, receipt)
        if restart and receipt.waiting:
            restart = None
            return serve_failed_restart(args, receipt)
        if restart and restart["outcome"] in PENDING:
            receipt.save(outcome="starting", retry_at=None)
        token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
        try:
            transport = GitHubTransport(token)
        except ValueError as error:
            cause = os.environ.get("FLEET_TOKEN_ERROR") or "GH_TOKEN and GITHUB_TOKEN are empty"
            raise ValueError(f"{error}: {cause}") from None
        projects, configs = projects_at(args.roots)
        if restart and restart["outcome"] in PENDING:
            answered = first_answer(transport)
            if not configs:
                answered.set()
        load_machine()
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        poller = Poller(configs, transport)
        tracking = CodeTracking(projects, poller, root=CODE_ROOT, started=started,
                                card_writer=CardWriter(poller.card_field, transport.graphql),
                                accounts_database=accounts.path, restart=receipt.record if restart else None)
        binding = True
        with make_server((args.bind, args.port), tracking, token=os.environ.get("FLEET_API_TOKEN"),
                         host_names=args.host_name) as server:
            binding = False
            flight = InFlight()
            flight.watch(server)
            tracking.register_projects()
            stop = Event()
            lock = Lock()
            first_read = None
            worker = Thread(target=poller.run, args=(stop,), daemon=True)
            roots = [str(root.resolve()) for root in args.roots]
            address = "127.0.0.1" if args.bind == "0.0.0.0" else args.bind
            command = shlex.join(["fleet", "loop", *roots, "--tracking", f"http://{address}:{args.port}"])
            exit_stale = exit_when_stale(CODE_ROOT, started, flight, lambda: Thread(target=server.shutdown).start(),
                                         launchd=launchd, accounts=accounts,
                                         carry=receipt.pending_wake if receipt else dict)

            def on_stale():
                try:
                    if receipt and receipt.record:
                        with lock:
                            receipt.sync()
                            wake_after_retries(Orca(timeout=30), receipt)
                except Exception as error:
                    print(f"fleet serve: could not settle the restart wake: {error}", file=sys.stderr)
                exit_stale()

            supervisor = Supervisor(tracking.accounts, poller, configs, Orca(timeout=30),
                                    worktree=roots[0], loop_command=command,
                                    on_stale=on_stale)
            supervisor_worker = Thread(target=supervisor.run, args=(stop,), daemon=True)
            worker.start()
            try:
                supervisor_worker.start()
                if restart and restart["outcome"] in PENDING:
                    repositories = [config["repository"] for config in configs]
                    first_read = Thread(target=await_first_read, daemon=True,
                                        args=(answered, poller, repositories, receipt, tracking, lock, stop, clock))
                    first_read.start()
                server.serve_forever()
            except KeyboardInterrupt:
                pass
            finally:
                flight.drain(DRAIN_SECONDS)
                stop.set()
                worker.join(timeout=10)
                if supervisor_worker.ident is not None:
                    supervisor_worker.join()
                if first_read is not None:
                    first_read.join()
    except Exception as error:
        if restart and restart["outcome"] in PENDING:
            print(f"fleet serve: restart at {started} failed: {error}", file=sys.stderr)
            permanent = isinstance(error, (ImportError, SyntaxError)) or binding and isinstance(error, OSError)
            receipt.save(**failed_start(restart, error, permanent=permanent, now=clock()))
            return serve_failed_restart(args, receipt)
        if not isinstance(error, (AccountsStoreError, ConfigError, OSError, StoreError, ValueError, OverflowError)):
            raise
        print(f"fleet serve: {error}", file=sys.stderr)
        return 1
    return 0


def first_answer(transport):
    answered, read = Event(), transport.rest

    def rest(*args, **kwargs):
        response = read(*args, **kwargs)
        if response.status in (200, 304):
            answered.set()
        return response

    transport.rest = rest
    return answered


def await_first_read(answered, poller, repositories, receipt, tracking, lock, stop, clock):
    due = clock() + FIRST_READ_SECONDS
    while not answered.wait(FIRST_READ_STEP):
        if stop.is_set():
            return
        if clock() < due:
            continue
        errors = [f"{repository} {source}: {sample['error']}" for repository in repositories
                  for source, sample in poller.snapshot(repository).items() if sample["error"]]
        cause = RuntimeError(f"the first GitHub read has not succeeded: {errors[0] if errors else 'no response'}")
        with lock:
            late = failed_start(receipt.record, cause, permanent=False, now=clock())
            tracking.restart = receipt.save(**late | {"outcome": "starting"})
        due = late["retry_at"]
    with lock:
        tracking.restart = receipt.save(outcome="started", error=None, retry_at=None)


def serve_failed_restart(args, receipt):
    started = receipt.target
    tracking = CodeTracking({}, None, root=CODE_ROOT, started=started, restart=receipt.record)
    with make_server((args.bind, args.port), tracking, token=os.environ.get("FLEET_API_TOKEN"),
                     host_names=args.host_name) as server:
        class StatusOnly(server.RequestHandlerClass):
            def read(self, route, repo, params):
                if route == "status":
                    return super().read(route, repo, params)
                self.write(route, repo, params)

            def write(self, route, repo, params):
                self.send_json({"error": (receipt.record or {}).get("error")}, 503)

        server.RequestHandlerClass = StatusOnly
        flight = InFlight()
        flight.watch(server)
        step = exit_when_stale(CODE_ROOT, started, flight, server.shutdown, launchd=True, accounts=receipt.accounts,
                               carry=receipt.pending_wake)
        stop = Event()

        def settle():
            receipt.sync()
            wake_after_retries(Orca(timeout=30), receipt)
            tracking.restart = receipt.record

        def watch():
            while not stop.wait(INTERVAL):
                for part in (settle, step):
                    try:
                        part()
                    except Exception as error:
                        print(f"fleet serve: could not {part.__name__} the restart: {error}", file=sys.stderr)
                if (receipt.ready and not report(started, CODE_ROOT)["stale"]
                        and flight.close_if_idle(lambda: True)):
                    server.shutdown()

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
