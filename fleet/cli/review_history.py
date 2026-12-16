import json
from argparse import ArgumentTypeError
from functools import partial
from hashlib import sha256
from itertools import pairwise
from math import floor
from pathlib import Path

from fleet.cli.force_land import require_operator
from fleet.cli.lease import _issue_number
from fleet.cli.start import Refused, add_common, find_ticket
from fleet.github.checkout import common_directory, contains_commit, read_checkout
from fleet.loop.run.board import IN_FLIGHT
from fleet.loop.run.custody import replacement_lock
from fleet.loop.run.settlement import fresh_head
from fleet.store import open_project
from fleet.store.authors import COMMIT, history_gap
from fleet.store.review_history import Proof, Unproven, inspect_history, recover_bases

ZERO = "0" * 40


def add_parser(verbs):
    parser = verbs.add_parser("review-history", help="recover starting commits that keep a green head from review")
    actions = parser.add_subparsers(required=True)
    inspect = actions.add_parser("inspect", help="prove the missing starting commits without writing")
    repair = actions.add_parser("repair", help="operator: record the starting commits an inspection proved")
    for verb, action in ((inspect, run_inspect), (repair, run_repair)):
        verb.add_argument("issue", type=_issue_number)
        verb.add_argument("commit", type=commit_arg, help="full SHA of the pushed head waiting for review")
        add_common(verb, action)
    repair.add_argument("--expect", required=True, metavar="PROOF", help="the proof value the inspection printed")
    repair.set_defaults(operator_shell=True)


def commit_arg(value):
    if not COMMIT.fullmatch(value):
        raise ArgumentTypeError("commit must be a full 40-character SHA")
    return value


def run_inspect(args, controls):
    prove = prover(args, controls)
    history = inspect_history(controls.accounts.path, controls.project.database, controls.project.repository, args.issue)
    proof = prove(history)
    ordinals = {entry["dispatch"]: str(number) for number, entry in enumerate(history.sessions, 1)}
    return {"issue": args.issue, "commit": args.commit, "sessions": len(history.sessions),
            "starting_commits": {ordinals[dispatch]: base for dispatch, base in proof.bases.items()},
            "proof": proof.digest}


def run_repair(args, controls):
    project = controls.project
    with open_project(project.database) as store:
        require_operator(store)
        try:
            with (replacement_lock(project.database, args.issue, "coder", blocking=False),
                  replacement_lock(project.database, args.issue, "reviewer", blocking=False)):
                changed = controls.accounts.reservations(recover_bases, store, project.database, project.repository,
                                                         args.issue, args.commit, args.expect, prover(args, controls))
        except BlockingIOError:
            raise Refused(f"a worker start for #{args.issue} is in progress") from None
    return {"issue": args.issue, "commit": args.commit, "proof": args.expect, "changed": changed}


def prover(args, controls):
    project = controls.project
    _, info = find_ticket(controls, args.issue)
    if fresh_head(project.repository, info.branch) != args.commit:
        raise Refused(f"{args.commit[:7]} is not the pushed head of #{args.issue}")
    return partial(prove, repo=project.repository, commit=args.commit, branch=info.branch, host=controls.host,
                   source=project.hosts[controls.host])


def prove(history, *, repo, commit, branch, host, source):
    sessions, state = history.sessions, history.round
    names = [f"coder session {number} of {len(sessions)}" for number in range(1, len(sessions) + 1)]
    missing = [index for index, entry in enumerate(sessions) if not entry["base"]]
    if not missing:
        raise Unproven("no recorded coder session is missing its starting commit")
    if missing[0] == 0:
        raise Unproven(f"{names[0]} has no earlier known start")
    check_idle(history)
    if state.host != host:
        raise Unproven("the ticket's worktree is on another host; inspect it there")
    if state.branch != branch or state.head_sha not in (None, commit):
        raise Unproven("the saved round names another branch or head")
    checkout = check_checkout(state, commit, source)
    launches = [launch_of(history, entry, name, state) for entry, name in zip(sessions, names)]
    if any(later.reserved_at <= earlier.reserved_at for earlier, later in pairwise(launches)) or any(
            launch.reserved_at > entry["started_at"] for launch, entry in zip(launches, sessions)):
        raise Unproven("coder sessions and launch records are in a different order")
    check_log(checkout.head_log, "worktree")
    check_log(checkout.branch_log, "branch")
    check_switches(checkout, branch, sessions[0]["started_at"])

    bases, windows, filled = {}, {}, [dict(entry) for entry in sessions]
    for index, (entry, launch, name) in enumerate(zip(sessions, launches, names)):
        if entry["base"]:
            found = heads_during(checkout.head_log, launch.reserved_at, entry["started_at"])
            agreed = entry["base"] in found
        else:
            anchor = max(known for known in range(index) if sessions[known]["base"])
            end = settled_by(history, launches[anchor], launch, entry["started_at"])
            if index + 1 < len(launches) and launches[index + 1].reserved_at <= end:
                raise Unproven(f"{name} overlaps the next session")
            windows[entry["dispatch"]] = [launch.reserved_at, end]
            found = heads_during(checkout.head_log, launch.reserved_at, end)
            if len(found) != 1 or found != heads_during(checkout.branch_log, launch.reserved_at, end):
                raise Unproven(f"the branch moved while {name} was starting")
            bases[entry["dispatch"]] = filled[index]["base"] = found[0]
            agreed = True
        if not agreed or launch.start.get("base") not in (None, filled[index]["base"]):
            raise Unproven(f"{name} has conflicting starting commits")
    if gap := history_gap(filled, lambda base: contains_commit(checkout.top, base, commit)):
        raise Unproven(gap)
    evidence = {"repository": repo, "issue": state.issue, "commit": commit, "branch": branch, "host": host,
                "worktree": str(checkout.top), "sessions": sessions, "bases": bases, "windows": windows,
                "launches": [[launch.request, launch.terminal, launch.reserved_at] for launch in launches]}
    return Proof(sha256(json.dumps(evidence, sort_keys=True).encode()).hexdigest(), bases, evidence)


def check_idle(history):
    state, listed = history.round, {entry["dispatch"] for entry in history.sessions}
    if state is None:
        raise Unproven("the ticket has no saved round")
    if history.leased:
        raise Unproven("the ticket has an active lease")
    if state.state in IN_FLIGHT or history.controlled:
        raise Unproven("the ticket is with CI, review, landing or a release")
    if any(launch.uncertain or launch.settled_at is None and launch.dispatch not in listed for launch in history.launches):
        raise Unproven("a worker start is pending or uncertain")
    if history.shared:
        raise Unproven("another ticket used this worktree")


def check_checkout(state, commit, source):
    checkout, origin = read_checkout(state.worktree), common_directory(source)
    if checkout is None or checkout.top != Path(state.worktree).resolve() or checkout.common != origin:
        raise Unproven("the saved worktree is not a checkout of this project on a branch")
    if checkout.branch != state.branch or checkout.head != commit or not checkout.clean:
        raise Unproven(f"{commit[:7]} is not the clean head of the saved worktree")
    return checkout


def launch_of(history, entry, name, state):
    found = [launch for launch in history.launches if launch.dispatch == entry["dispatch"]]
    if len(found) != 1 or not found[0].request.startswith("worker_start:") or not found[0].start:
        raise Unproven(f"{name} has no single launch record")
    launch = found[0]
    if (launch.host != state.host or not launch.worktree
            or Path(launch.worktree).resolve() != Path(state.worktree).resolve()
            or {launch.route, launch.start.get("route")} != {entry["route"]} or launch.start.get("host") != state.host):
        raise Unproven(f"{name} ran on another host, worktree or route")
    return launch


def check_log(log, kind):
    if (not log or log[0].old != ZERO or any(move.new == ZERO for move in log)
            or any(later.old != earlier.new or later.at < earlier.at for earlier, later in pairwise(log))):
        raise Unproven(f"the {kind} history is missing or discontinuous")


def check_switches(checkout, branch, started_at):
    switches = [move for move in checkout.head_log if move.message.startswith("checkout:")]
    if (checkout.head_log[-1].new != checkout.head or checkout.branch_log[-1].new != checkout.head
            or any(move.at >= floor(started_at) for move in switches)
            or switches and not switches[-1].message.endswith(f" to {branch}")
            or any(move.message.startswith("Branch: renamed") for move in checkout.branch_log)):
        raise Unproven("the worktree switched branches after its first coder session")


def settled_by(history, anchor, launch, started_at):
    earlier = [other for other in history.launches if other.dispatch and other.dispatch != launch.dispatch
               and anchor.reserved_at <= other.reserved_at <= launch.reserved_at]
    if any(other.exited_at is None for other in earlier):
        raise Unproven("an earlier worker has no confirmed exit")
    return max(started_at, *(other.exited_at for other in earlier))


def heads_during(log, start, end):
    before = [move.new for move in log if move.at < floor(start)]
    return [*before[-1:], *(move.new for move in log if floor(start) <= move.at <= floor(end))]
