"""fleet watch: leave a background watcher that texts this session one line when CI or a command ends.

`fleet watch ci <sha>` and `fleet watch -- <command>` open an Orca terminal and return. The
terminal runs the same verb with --wait (CI) or --exit-code (a command), which sends the result.
"""

import os
import shlex
import sys
import time
from argparse import REMAINDER
from pathlib import Path

from fleet.cli.track import TrackingError, api
from fleet.orca import Orca, OrcaError

FLEET = Path(__file__).resolve().parents[2] / "bin" / "fleet"
POLL_SECONDS = 10
CI_LIMIT_SECONDS = 3 * 3600
PASSED = {"success", "neutral", "skipped"}
sleep, clock = time.sleep, time.monotonic


def add_parser(verbs):
    parser = verbs.add_parser("watch", help="text this session when CI for a commit or a command finishes")
    parser.add_argument("--to", default=os.environ.get("ORCA_TERMINAL_HANDLE"),
                        help="terminal to text (default: this session's)")
    parser.add_argument("--wait", action="store_true", help="watch in the foreground (the watcher itself)")
    parser.add_argument("--exit-code", type=int, help="report a finished command (the watcher itself)")
    parser.add_argument("--repo", default=os.environ.get("FLEET_REPO"), help="owner/name (default: FLEET_REPO)")
    parser.add_argument("target", nargs=REMAINDER, help="ci <sha>, or -- <command>")
    parser.set_defaults(run_watch=run)


def run(args):
    target = args.target
    if not args.to:
        return fail("no session terminal; set ORCA_TERMINAL_HANDLE or pass --to")
    if len(target) == 2 and target[0] == "ci" and len(target[1]) >= 7:
        if not args.repo:
            return fail("watching CI needs --repo or FLEET_REPO")
        if args.wait:
            return notify(args.to, wait_ci(args.repo, target[1]))
        title = f"watch ci {target[1][:7]}"
        command = f"{shlex.join(watcher(args, '--wait', 'ci', target[1]))}; exit"
    elif len(target) > 1 and target[0] == "--":
        label = shlex.join(target[1:])
        if args.exit_code is not None:
            here = os.environ.get("ORCA_TERMINAL_HANDLE")
            output = f"; output in terminal {here}" if here else ""
            return notify(args.to, f"watch: `{label}` exited {args.exit_code}{output}")
        title = f"watch {label}"[:60]
        # shortcut: $? is POSIX shell syntax; a Windows-shell host needs its own form.
        command = f'{label}; {shlex.join(watcher(args))} --exit-code "$?" -- {label}'
    else:
        return fail("expected `ci <sha>` (at least 7 characters) or `-- <command>`")
    here = Path.cwd()
    root = next((path for path in (here, *here.parents) if (path / ".git").exists()), here)
    if root != here:
        command = f"cd {shlex.quote(str(here))} && {{ {command}; }}"
    try:
        handle = Orca(timeout=10).open_terminal(worktree=str(root), title=title, command=command)
    except OrcaError as error:
        return fail(f"could not open the watcher terminal: {error}")
    print(handle)
    return 0


def watcher(args, *flags):
    # The watcher's terminal may not inherit this session's environment; the token stays in the host's.
    api_url = os.environ.get("FLEET_API_URL")
    return [*(("env", f"FLEET_API_URL={api_url}") if api_url else ()), str(FLEET), "watch", "--to", args.to, *(("--repo", args.repo) if args.repo else ()), *flags]


def wait_ci(repo, sha):
    """Return one line once every workflow run for sha has completed, or when the limit passes."""
    deadline, problem = clock() + CI_LIMIT_SECONDS, ""
    while clock() < deadline:
        try:
            sample, problem = api("runs", repo=repo), ""
        except TrackingError as error:
            sample, problem = None, f" (last read: {error})"
        rows = [row for row in ((sample or {}).get("data") or {}).values()
                if isinstance(row, dict) and str(row.get("head_sha", "")).startswith(sha)]
        if rows and not (sample or {}).get("stale") and all(row.get("status") == "completed" for row in rows):
            failed = [row for row in rows if row.get("conclusion") not in PASSED]
            if not failed:
                return f"CI {sha[:7]}: green ({len(rows)} runs)"
            return f"CI {sha[:7]}: red: " + ", ".join(
                f"{row.get('name')} {row.get('conclusion')} {row.get('html_url')}" for row in failed) + (
                f"; read the first errors with `fleet ci errors {sha}` and download a run's artifacts "
                "with `fleet ci artifact <run> <name> --to <dir>`")
        sleep(POLL_SECONDS)
    return f"CI {sha[:7]}: not finished after {CI_LIMIT_SECONDS // 3600} h; watcher stopped{problem}"


def notify(terminal, line):
    try:
        Orca(timeout=10).send_text(terminal, line)
    except OrcaError:
        pass  # The session is gone: nobody is left to tell.
    return 0


def fail(message):
    print(f"fleet watch: {message}", file=sys.stderr)
    return 1
