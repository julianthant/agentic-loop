"""fleet install and uninstall: write or remove the launchd entry that keeps fleet serve running."""

import os
import plistlib
import sys
from pathlib import Path

from fleet.config.machine import config_dir
from fleet.config.project import ConfigError, load_project

ROOT = Path(__file__).resolve().parents[2]
TEMPLATE = ROOT / "packaging" / "launchd" / "fleet-serve.plist"


def add_parser(verbs):
    install = verbs.add_parser("install", help="write the launchd entry for fleet serve and print how to load it")
    install.add_argument("roots", nargs="+", type=Path, metavar="PROJECT_ROOT")
    install.add_argument("--bind", help="IPv4 address for fleet serve to bind")
    install.add_argument("--port", type=int, help="HTTP port for fleet serve")
    install.add_argument("--host-name", action="append", default=[], help="additional permitted HTTP hostname")
    install.set_defaults(run_install=run_install)
    uninstall = verbs.add_parser("uninstall", help="remove the launchd entry for fleet serve")
    uninstall.set_defaults(run_install=run_uninstall)


def render(serve_arguments, *, environ, log):
    """The template with this machine's fleet, PATH, log and serve arguments filled in."""
    plist = plistlib.loads(TEMPLATE.read_bytes())
    fills = {"@FLEET@": [str(ROOT / "bin" / "fleet")], "@SERVE_ARGUMENTS@": serve_arguments}
    plist["ProgramArguments"] = [value for item in plist["ProgramArguments"] for value in fills.get(item, [item])]
    plist["EnvironmentVariables"]["PATH"] = environ.get("PATH", "/usr/bin:/bin")
    if environ.get("FLEET_API_TOKEN"):  # a non-loopback bind refuses to start without it
        plist["EnvironmentVariables"]["FLEET_API_TOKEN"] = environ["FLEET_API_TOKEN"]
    plist["StandardOutPath"] = plist["StandardErrorPath"] = str(log)
    return plist


def entry(plist_label, home):
    return home / "Library" / "LaunchAgents" / f"{plist_label}.plist"


def run_install(args, *, environ=os.environ, home=None, uid=None):
    try:
        roots = [root.resolve() for root in args.roots]
        for root in roots:
            load_project(root)
        serve_arguments = [str(root) for root in roots]
        for flag, value in (("--bind", args.bind), ("--port", args.port)):
            if value is not None:
                serve_arguments += [flag, str(value)]
        for name in args.host_name:
            serve_arguments += ["--host-name", name]
        plist = render(serve_arguments, environ=environ, log=config_dir(environ) / "fleet-serve.log")
        path = entry(plist["Label"], home or Path.home())
        content = plistlib.dumps(plist)
        if path.is_file() and path.read_bytes() == content:
            print(f"fleet install: {path} is up to date")
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
            path.chmod(0o600)
            print(f"fleet install: wrote {path}")
    except (ConfigError, OSError) as error:
        print(f"fleet install: {error}", file=sys.stderr)
        return 1
    domain = f"gui/{os.getuid() if uid is None else uid}"
    print("Load it (safe to repeat; it restarts the service):")
    print(f"launchctl bootout {domain}/{plist['Label']} 2>/dev/null; launchctl bootstrap {domain} '{path}'")
    return 0


def run_uninstall(args, *, home=None, uid=None):
    label = plistlib.loads(TEMPLATE.read_bytes())["Label"]
    path = entry(label, home or Path.home())
    try:
        path.unlink(missing_ok=True)
    except OSError as error:
        print(f"fleet uninstall: {error}", file=sys.stderr)
        return 1
    print(f"fleet uninstall: removed {path}")
    print("Stop the service (safe to repeat):")
    print(f"launchctl bootout gui/{os.getuid() if uid is None else uid}/{label} 2>/dev/null || true")
    return 0
